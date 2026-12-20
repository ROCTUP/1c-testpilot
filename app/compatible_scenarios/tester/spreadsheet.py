"""CheckTemplate on the exported MXL and the original spreadsheet field."""
import json
import time

import _artifacts as A
import _checks
import _code_execution
import _document_exports as Export
import _element_observation as E
import _mxl_document as D
import _mxl_reader as M
import _reference_common as C
import _reference_files as Files
import _refs
import _snapshots
from _report_table_projection import exact_area
import guids as G

from compatible_scenarios.shared.bsl import strings
from compatible_scenarios.shared.bsl.language import Failure, Map, Structure, TypeValue, string


SIGNATURE = '92b895ac-0620-4a28-a128-76e2bd1a5ca4'


def template_path(program):
    primary = program.path.with_suffix('.mxl')
    candidates = [primary]
    if primary.stem.lower().endswith(('.1c', '.1cm')):
        candidates.append(primary.with_name(primary.stem.rsplit('.', 1)[0] + '.mxl'))
    paths = []
    for candidate in candidates:
        try:
            A.own_components(program.root, candidate)
            A.regular(candidate)
        except FileNotFoundError:
            continue
        except (A.ArtifactError, OSError, ValueError) as exc:
            raise Failure('invalid_template_path', 'Use a regular MXL file inside the scenario root.',
                          template=str(candidate)) from exc
        paths.append(candidate)
    if len(paths) != 1:
        code = 'ambiguous_template' if paths else 'template_missing'
        message = ('More than one MXL template matches this scenario.' if paths else
                   'Export the MXL template next to the scenario that calls CheckTemplate.')
        raise Failure(code, message, template=str(primary))
    return paths[0]


def regions(model):
    if 'cells' in model.issues:
        raise Failure('template_unavailable', 'The MXL cell contents could not be established.')
    height, width = model.structure.height, model.structure.width
    rectangles = []
    signature = model.cells.get((height - 1, 1), {}).get('text')
    if signature == SIGNATURE:
        try:
            ranges = json.loads(model.cells.get((height, 1), {}).get('text'))
            if not isinstance(ranges, list):
                raise ValueError('Expected an array of ranges.')
            for item in ranges:
                top, left, bottom, right = (item[key] for key in ('Top', 'Left', 'Bottom', 'Right'))
                if (any(type(n) is not int or n < 1 for n in (top, left, bottom, right))
                        or top > bottom or left > right):
                    raise ValueError('Invalid template rectangle.')
                rectangles.append((top, left, bottom, right))
        except (TypeError, KeyError, ValueError, RecursionError) as exc:
            raise Failure('invalid_template', 'The saved Tester template ranges are malformed.') from exc
        height -= 2
    if not rectangles:
        if height <= 0 or width <= 0:
            raise Failure('template_empty', 'The MXL template contains no cells or comparison ranges.')
        rectangles.append((1, 1, height, width))
    return height, rectangles


def expected_text(model, cell, height):
    record = model.cells.get(cell) if cell[0] <= height else None
    if record is None or record['data'] is False:
        return ''
    if record['text'] is None:
        raise Failure('template_unavailable', 'The display text of the template cell is unavailable.',
                      address=D.address(cell))
    return record['text']


def compare_text(original, actual, parameters, tick):
    if original == '{*}':
        return bool(actual.strip())
    if not (original.startswith('{') and original.endswith('}')):
        return original.lower() == actual.lower()
    pattern = original.strip()[1:-1]
    if '%' in pattern and parameters is not None:
        if not isinstance(parameters, (Map, Structure)) or not parameters:
            raise Failure('scenario_failed', 'The template requires named values in __ for substitution.')
        pairs = list(parameters.items())
        if any(not isinstance(key, str) for key, _ in pairs):
            raise Failure('scenario_failed', 'Template substitution names must be strings.')
        for key, value in sorted(pairs, key=lambda pair: len(strings.units(pair[0])), reverse=True):
            tick()
            variable, replacement = '%' + key, string(value)
            size = len(pattern) + pattern.count(variable) * (len(replacement) - len(variable))
            strings.limit(size, 1000000, 'String')
            pattern = pattern.replace(variable, replacement)
    star = pattern.find('*')
    if star < 0:
        return pattern == actual
    if star == 0:
        return strings.call('strendswith', [actual, pattern[1:]], string, tick)
    return strings.call('strstartswith', [actual, pattern[:star]], string, tick)


def compare(runtime, host, obj, program, path):
    deadline = host.deadline
    budget = runtime._document_export_storage().memory_bytes
    client = host.client
    stamp = E.transport_stamp(client)
    try:
        with Files.copy_manager_target(runtime, A.Destination(program.root, path), deadline) as source:
            closed = source.registry.closed
            model = D.read(source.path, budget=budget, deadline=deadline, closed=closed)
            height, rectangles = regions(model)
            positions = sum((bottom - top + 1) * (right - left + 1) for top, left, bottom, right in rectangles)
            if positions > host.evaluation_limit - host.ticks:
                raise Failure('scenario_limit', 'The template ranges exceed the remaining scenario evaluation budget.')

            pending = []
            for top, left, bottom, right in rectangles:
                for row in range(top, min(bottom, height) + 1):
                    for column in range(left, right + 1):
                        record = model.cells.get((row, column))
                        if record and record['data'] is not False and record['text'] is None:
                            pending.append(D.address((row, column)))
                    C.check(deadline, closed)
            if pending:
                values, _ = Export.resolve_bytes(runtime, client, source, tuple(dict.fromkeys(pending)),
                                                  budget - model.size_bytes, deadline, closed)
                model = model.with_presentations(values)
                if model.size_bytes > budget:
                    raise Failure('scenario_limit', 'The resolved template exceeds the document reading budget.')
            E.require_origin(runtime, client, stamp)
            with E.observing(runtime, client, 'check_template',
                             budget=E.ReadBudget(client, seconds=max(0, deadline - time.monotonic()))) as reader:
                target = reader.lookup(obj.data['key'], obj.data['handle'])
                if target.get('type') != 'SpreadsheetDocumentField':
                    raise Failure('unsupported_element_type', 'CheckTemplate requires a spreadsheet document field.')
                parameters = host.globals['__']
                tick = lambda: host.tick(**host.location)
                for top, left, bottom, right in rectangles:
                    for row in range(top, bottom + 1):
                        for column in range(left, right + 1):
                            tick()
                            C.check(deadline, closed)
                            cell = (row, column)
                            original = expected_text(model, cell, height)
                            actual = (exact_area(reader, target, G.GET_AREA_TEXT, cell) or '').replace('\r\n', '\n')
                            if not compare_text(original, actual, parameters, tick):
                                reader.verify()
                                address = D.address(cell)
                                raise Failure('assertion_failed', f'The spreadsheet template differs at {address}.',
                                              address=address, expected=original, actual=actual, template=str(path))
                reader.verify()
    except (M.PresentationUnavailable, Export.F.Unavailable) as exc:
        raise Failure('template_unavailable', str(exc), template=str(path)) from exc
    except (M.Invalid, M.Unsupported) as exc:
        raise Failure('invalid_template', str(exc), template=str(path)) from exc
    except (A.ArtifactError, C.Failure) as exc:
        code = 'scenario_timeout' if time.monotonic() >= deadline else exc.code
        raise Failure(code, str(exc), template=str(path)) from exc
    except M.Cancelled as exc:
        raise Failure('operation_cancelled', 'Template comparison was cancelled.', template=str(path)) from exc
    except (_checks.Failure, _code_execution.Failure, _refs.RefError, _snapshots.Failure, OSError, RuntimeError) as exc:
        if isinstance(exc, TimeoutError) and time.monotonic() >= deadline:
            raise Failure('scenario_timeout', 'Scenario deadline expired.', template=str(path)) from exc
        result = E.failure(exc, template=str(path))
        result.pop('ok', None)
        raise Failure(result.pop('code'), result.pop('error'), **result) from exc


def check(adapter, program, args):
    from compatible_scenarios.tester.platform_methods import native

    name, source, kind, template = (args + [None] * 4)[:4]
    if template is not None:
        raise Failure('unsupported_scenario', 'CheckTemplate requires the exported .mxl next to the scenario file.')
    path = template_path(program)
    if isinstance(kind, TypeValue) and kind.name == 'testedformfield':
        kind = 'field'
    if kind is not None and (not isinstance(kind, str) or kind.casefold() not in ('field', 'поле')):
        raise Failure('unsupported_element_type', 'CheckTemplate requires a tested spreadsheet document field.')
    obj = adapter.field(name, source, kind, allow_row_navigation=False)
    adapter.check_owner(obj)
    if obj.data.get('type') != 'SpreadsheetDocumentField':
        raise Failure('unsupported_element_type', 'CheckTemplate requires a spreadsheet document field.')
    native(adapter, 'check_template', dict(key=obj.data['key'], template=str(path)),
           lambda runtime: compare(runtime, adapter.host, obj, program, path))
