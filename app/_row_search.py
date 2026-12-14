"""Search displayed table values, with explicit scope and completeness."""
import functools
import inspect
import re
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr, TypeAdapter, ValidationError
import _protocol_stats


class RowCondition(BaseModel):
    model_config = ConfigDict(extra='forbid')
    column: Annotated[StrictStr, Field(min_length=1, description='Exact unique displayed column title or column_key from read_rows, not the technical column element name.')]
    text: StrictStr
    match: Literal['exact', 'contains', 'starts_with', 'ends_with'] = 'exact'


Conditions = Annotated[list[RowCondition], Field(min_length=1, max_length=32)]
Columns = Annotated[list[Annotated[StrictStr, Field(min_length=1)]], Field(min_length=1, max_length=100)]
MaxCellChars = Annotated[StrictInt, Field(ge=0)] | None
StartRow = Annotated[StrictInt, Field(ge=1)] | None
CELL_LIMIT_ACTIONS = dict.fromkeys(('read_rows', 'search', 'search_advanced', 'clear_list_search', 'get_selected_rows'), 'rows')
CELL_LIMIT_ACTIONS.update(find_rows='matches', get_current_row='row')
SCOPE_NOTE = ('Search is limited to selectable rows of the current table, respecting filters and '
              'collapsed groups. This is not a database-wide search.')
_HIGHLIGHT = re.compile(r'<b><colorstyle -46>(.*?)</></>', re.DOTALL)


def public_error(action, arguments):
    if invalid := _protocol_stats.argument_error(action, arguments):
        return invalid
    limit = arguments.get('max_cell_chars')
    if action in CELL_LIMIT_ACTIONS and limit is not None and (type(limit) is not int or limit < 0):
        return dict(ok=False, code='invalid_cell_limit', error='max_cell_chars must be a nonnegative integer (0 means unlimited).')
    if action == 'read_rows':
        from _table_details import options
        start = arguments.get('start_row')
        if start is not None and (type(start) is not int or start < 1):
            return dict(ok=False, code='invalid_start_row', error='start_row must be an integer starting at 1.')
        try:
            details = options(arguments.get('details'))
        except OutputError as exc:
            return dict(ok=False, code=exc.code, error=str(exc))
        if (start is not None and start > 1 and arguments.get('max_rows', 500) != 0
                and details.intersection(('hierarchy', 'row_data'))):
            return dict(ok=False, code='invalid_details',
                        error='Use start_row=1 to read hierarchy or row_data. A slice supports displayed values and column details.')


def limit_cells(result, slot, limit):
    """Project only returned string cells; keep original data and counts intact."""
    if not limit or not isinstance(result, dict) or not isinstance(result.get(slot), list):
        return result
    rows = result[slot]
    truncated = {}
    projected = []
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            projected.append(row)
            continue
        changes = {k: value[:limit] for k, value in row.items() if isinstance(value, str) and len(value) > limit}
        for column in changes:
            truncated.setdefault(column, []).append(index)
        projected.append(dict(row, **changes) if changes else row)
    return dict(result, **{slot: projected}, truncated_cells=truncated) if truncated else result


def limited_result(action, result, limit):
    if not limit or not isinstance(result, dict):
        return result
    result = limit_cells(result, CELL_LIMIT_ACTIONS[action], limit)
    if action == 'read_rows' and isinstance(result.get('row_data'), list):
        changes = []
        records = []
        for record in result['row_data']:
            value = record.get('value')
            if record.get('type') == 'string' and isinstance(value, str) and len(value) > limit:
                changes.append(dict(index=record['index'], field=record['field']))
                record = dict(record, value=value[:limit])
            records.append(record)
        if changes:
            result = dict(result, row_data=records, row_data_truncated=changes)
    # Standard search can return the actual partial read inside its failure.
    # Never recurse into arbitrary application values, just the known envelope.
    if action in ('search', 'search_advanced', 'clear_list_search') and isinstance(result.get('cause'), dict):
        cause = limit_cells(result['cause'], 'rows', limit)
        if cause is not result['cause']:
            result = dict(result, cause=cause)
    return result


def with_cell_limit(fn, action):
    sig = inspect.signature(fn)

    @functools.wraps(fn)
    def wrapped(*args, **kwargs):
        arguments = sig.bind(*args, **kwargs).arguments
        invalid = public_error(action, arguments)
        if invalid is not None:
            return invalid
        return limited_result(action, fn(*args, **kwargs), arguments.get('max_cell_chars'))
    return wrapped


class OutputError(ValueError):
    def __init__(self, code, message, **details):
        super().__init__(message)
        self.code = code
        self.details = dict(details, code=code)


def output_options(columns, text_format):
    if text_format not in ('plain', 'raw'):
        raise OutputError('invalid_text_format', 'text_format must be plain or raw.')
    try:
        columns = TypeAdapter(Columns).validate_python(columns) if columns is not None else None
    except ValidationError as exc:
        raise OutputError('invalid_columns', 'columns must be a nonempty list of column titles.') from exc
    if columns is not None and len(set(columns)) != len(columns):
        raise OutputError('invalid_columns', 'Return each column title only once.')
    return columns


def output_titles(S, c, key, columns):
    if columns is None:
        return []
    # Re-resolve observation-local qualified keys, never pass them to GotoRow.
    from _table_details import discover
    catalog = discover(S, c, key)
    if catalog is not None:
        catalog.inspect_collisions()
        catalog.validate(columns)
        return catalog.candidate_titles()
    titles = [o.get('title') for o in S._table_columns(c, key)]
    if any(titles.count(column) > 1 for column in columns):
        raise OutputError('ambiguous_column', 'Several table columns have a requested title.')
    return titles


def project(rows, columns, text_format, titles=()):
    if columns is not None:
        if not rows and any(column not in titles for column in columns):
            raise OutputError('column_unverified', 'The empty table does not confirm the requested column titles.')
        if any(column not in row for row in rows for column in columns):
            raise OutputError('column_not_returned', 'A requested column was not returned by the table.')
    def text(value):
        return _HIGHLIGHT.sub(r'\1', value) if text_format == 'plain' and isinstance(value, str) else value
    return [{k: text(row[k]) for k in (columns if columns is not None else row)} for row in rows]


def matches_row(row, conditions, case_sensitive):
    for condition in conditions:
        value, text = _HIGHLIGHT.sub(r'\1', row[condition.column]), condition.text
        if not case_sensitive:
            value, text = value.casefold(), text.casefold()
        if not (value == text if condition.match == 'exact' else
                text in value if condition.match == 'contains' else
                value.startswith(text) if condition.match == 'starts_with' else value.endswith(text)):
            return False
    return True


def search(S, c, key, handle, conditions, columns, case_sensitive, max_rows, max_matches, text_format='plain'):
    out = dict(ok=False, target=key, scope='current_table', scope_note=SCOPE_NOTE,
               comparison='displayed_text', rows_checked=0, row_count=None,
               complete=False, matches=[], match_count=None, returned_matches=0,
               matches_truncated=False)

    def fail(code, error, **extra):
        return dict(out, code=code, error=error, **extra)

    if S._key_class(key) != 'Table':
        return fail('invalid_table', 'Find rows requires a table.')
    try:
        columns = output_options(columns, text_format)
    except OutputError as exc:
        return fail(exc.code, str(exc), **{k:v for k,v in exc.details.items() if k != 'code'})
    try:
        conditions = TypeAdapter(Conditions).validate_python(conditions)
    except ValidationError as exc:
        return fail('invalid_search', 'Supply conditions as {column, text, match} objects and optional column titles.',
                    details=exc.errors(include_url=False, include_context=False, include_input=False))
    if type(case_sensitive) is not bool:
        return fail('invalid_search', 'case_sensitive must be a boolean.')
    if type(max_rows) is not int or not 1 <= max_rows <= 10000:
        return fail('invalid_row_limit', 'max_rows must be an integer from 1 to 10000.')
    if type(max_matches) is not int or not 1 <= max_matches <= 1000:
        return fail('invalid_match_limit', 'max_matches must be an integer from 1 to 1000.')
    required = list(dict.fromkeys([r.column for r in conditions] + (columns or [])))
    # Metadata can omit inherited captions (e.g. N); the returned row keys remain
    # authoritative. Detect known duplicate titles before selection changes.
    try:
        titles = output_titles(S, c, key, required)
    except OutputError as exc:
        return fail(exc.code, str(exc), **{k:v for k,v in exc.details.items() if k != 'code'})
    except Exception as exc:
        return fail('columns_unavailable', 'The table columns could not be checked: '+str(exc))
    try:
        read = S.tc_read_rows(key, handle, max_rows=max_rows, text_format='raw',
                             **({'columns': required} if columns is not None else {}))
    except Exception as exc:
        return fail('table_read_failed', 'The table could not be read: ' + str(exc))
    # Preserve selection/recording failure details. A failed read is not a negative search.
    out.update({k: v for k, v in read.items() if k not in
                ('ok', 'target', 'scope', 'rows', 'returned_rows', 'truncated')})
    if not read.get('ok'):
        return dict(out, code=read.get('code', 'table_read_failed'),
                    message='Search could not be completed. No conclusion about absent rows can be drawn.')
    rows = read.get('rows')
    count = read.get('row_count')
    count_valid = ((count is None and read.get('truncated') is True)
                   or (type(count) is int and isinstance(rows, list) and count >= len(rows)))
    if (not isinstance(rows, list) or not count_valid
            or any(not isinstance(r, dict) for r in rows)):
        return fail('rows_unavailable', 'The table read did not return a usable row set.')
    available = list(dict.fromkeys(k for r in rows for k in r))
    titles = list(dict.fromkeys([*titles, *(d.get('column_key') for d in read.get('column_details', []))]))
    for column in required:
        if rows and column not in available:
            return fail('column_not_returned', 'The requested column was not returned by the table.',
                        column=column, available_columns=available)
        if not rows and column not in titles:
            return fail('column_unverified', 'The empty table does not confirm this column title.', column=column)
        if any(column not in row or not isinstance(row[column], str) for row in rows):
            return fail('column_values_unavailable', 'Some rows have no readable text for this column.', column=column)

    found = [row for row in rows if matches_row(row, conditions, case_sensitive)]
    result_rows = project(found[:max_matches], columns, text_format, required)
    # Limits on scanned rows and returned matches are independent. No ordering or
    # stable row identity is implied by this selection-based native reader.
    complete = len(rows) == count and not read.get('truncated')
    out.update(ok=True, complete=complete, rows_checked=len(rows), matches=result_rows,
               match_count=len(found), returned_matches=len(result_rows),
               matches_truncated=len(found) > max_matches)
    if not complete:
        out['message'] = 'Only part of the table was checked. Matches and match_count cover checked rows only.'
    elif not found:
        out['message'] = 'No matches in the checked table rows; this does not establish absence from the database.'
    return out
