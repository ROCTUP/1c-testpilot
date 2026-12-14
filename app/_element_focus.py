"""Read a proved current form/editor without changing its state."""
from collections import Counter

import guids as G
import tc1c
import _checks as C
import _check_observation as N
import _check_tables as T
import _selection_proof as P
import _field_batches as B
import _element_observation as O
import _code_execution as E
import _snapshots
import _refs


SCALAR = frozenset(('InputField', 'CheckBoxField', 'RadioButtonField', 'LabelField',
                    'CalendarField', 'TrackBarField', 'ProgressBarField', 'PeriodField'))
DISPLAY_TEXT = frozenset(('InputField', 'CheckBoxField', 'RadioButtonField', 'LabelField'))


def current(reader, form):
    raw = reader.native(G.FORM_GET_CURRENT_ITEM, form, middle=reader.S.RC)
    obj = N.descriptor(raw, G.FORM_GET_CURRENT_ITEM, form['key'])
    if obj is None:
        return None
    actual = reader.nodes.get(obj['key'])
    if actual is None and reader.owner(obj['key']) == form['key']:
        actual = reader.lookup(obj['key'], obj.get('handle'))
    if not N.same(obj, actual) or reader.owner(obj['key']) != form['key']:
        C.fail('current_element_changed', 'The focused element could not be confirmed in the current form.')
    return actual


def verify_current(reader, form, original):
    if not O.same(original, current(reader, form)):
        C.fail('current_element_changed', 'The focus changed during reading.')


def field_details(reader, obj):
    details = {}
    if obj.get('type') in DISPLAY_TEXT:
        details['text'] = reader.optional(lambda: reader.text(obj, 'text'))
    if obj.get('type') in SCALAR:
        details['presentation'] = reader.optional(lambda: reader.text(obj, 'presentation'))
    if obj.get('type') == 'InputField':
        details['edit_text'] = reader.optional(lambda: reader.text(obj, 'edit_text'))
        details['drop_list_open'] = reader.optional(lambda: reader.flag(obj, G.DROP_LIST_IS_OPEN))
    return details


def column(reader, table):
    raw = reader.native(G.GET_CURRENT_ITEM, table, middle=reader.S.RC)
    item = N.descriptor(raw, G.GET_CURRENT_ITEM, table['key'])
    if item is None:
        return True, None
    known = reader.nodes.get(item['key'])
    if not N.same(item, known) or reader.S._table_owner(item['key']) != table['key']:
        C.fail('current_element_changed', 'The current column could not be confirmed.')
    return True, known


def editor(reader, form, focus, table):
    verify_current(reader, form, focus)
    value = reader.optional(lambda: column(reader, table))
    editing = reader.optional(lambda: reader.flag(table, G.CURRENT_MODE_IS_EDIT))
    col = value[1] if value else None
    if focus.get('class') == 'EditField' and value is not None and not N.same(focus, col):
        C.fail('current_element_changed', 'The focused column and current table column do not agree.')
    detail = dict(current_column=col, editing=editing)
    unavailable = {}
    if value is None:
        unavailable['current_column'] = 'column_state_unavailable'
    if editing is None:
        unavailable['editing'] = 'edit_mode_unavailable'
    if editing is True:
        if col is None or col.get('class') != 'EditField' or col.get('type') not in SCALAR:
            detail.update(edit_text=None, presentation=None)
            unavailable.update(edit_text='editor_unavailable', presentation='editor_unavailable')
        else:
            # These are editor values, not the accepted row values.
            if col.get('type') == 'InputField':
                detail['edit_text'] = reader.optional(lambda: reader.text(col, 'edit_text'))
            detail['presentation'] = reader.optional(lambda: reader.text(col, 'presentation'))
            for name in ('edit_text', 'presentation'):
                if name in detail and detail[name] is None:
                    unavailable[name] = 'editor_value_unavailable'
    return detail, unavailable


def single_cell(reader, table, col):
    if col is None or col.get('class') != 'EditField' or not col.get('name'):
        return None
    if reader.S._collection_parent(col['key']) != table['key']:
        return None  # A grouped column can return its neighbour's text.
    if sum(o.get('name') == col['name'] for o in reader.nodes.values()
           if o.get('class') == 'EditField' and reader.S._table_owner(o['key']) == table['key']) != 1:
        return None
    try:
        reader.session.check_budget()
        return reader.optional(lambda: P.current_cell(reader.S, reader.c, table, col['name'],
                                                       raw_value=True, exact_receiver=True))
    except B.Failure as exc:
        reader.session.guard()
        if exc.code != 'value_unavailable':
            raise
        return None


def coverage(evidence):
    rows = evidence['rows']
    if not rows:
        return dict(row_status='none', row=[], row_complete=True), {}
    if len(rows) != 1:
        C.fail('current_row_unavailable', 'The native response did not identify one current row.')
    data = rows[0]
    titles = Counter(o.get('title') for o in evidence['columns'])
    result, by_key, missing = {}, {}, []
    for col in evidence['columns']:
        title = col.get('title')
        reason = None
        if not title or titles[title] != 1:
            reason = 'column_title_ambiguous'
        elif not evidence['native'] and evidence['direct'].get(title) != col:
            reason = 'column_mapping_unavailable'
        elif title not in data:
            reason = 'column_value_unavailable'
        elif data[title] is None or (0, title) in evidence['markers']:
            reason = 'column_value_unavailable'
        else:
            result[title] = data[title]
            by_key[col['key']] = data[title]
        if reason:
            missing.append(dict(name=col.get('name'), title=title, reason=reason))
    known_titles = {o.get('title') for o in evidence['columns']}
    for title in data:
        if title not in known_titles:
            missing.append(dict(name=None, title=title, reason='column_mapping_unavailable'))
    out = dict(row_status='present', row=[result], row_complete=bool(evidence['columns']) and not missing)
    if missing:
        out['unavailable_columns'] = missing
    return out, by_key


def table_details(reader, form, focus, table, include_row):
    def sample():
        return editor(reader, form, focus, table)
    first = sample()
    result, unavailable = first
    result = dict(result, table=O.compact(table))
    unavailable = dict(unavailable)
    col = first[0]['current_column']
    if col is not None:
        result['current_column'] = {k: col.get(k) for k in ('key', 'handle', 'name', 'title')}
    if include_row:
        native = O.available(reader.S, reader.c, G.GET_CURRENT_ROW, '8.5.1')
        evidence = None
        for use_native in ([True, False] if native else [False]):
            try:
                evidence = T.Reader(reader, table, allow_edit=True).current(
                    evidence=True, sample=sample, use_native=use_native)
                break
            except (C.Failure, tc1c.OperationError) as exc:
                reader.session.guard()
                stable = (isinstance(exc, C.Failure) and exc.code in ('current_row_unavailable', 'column_unverified',
                                'value_unavailable', 'element_state_unavailable', 'check_state_unavailable')
                          or isinstance(exc, tc1c.OperationError) and exc.status in (8, 9, 10, 11, 12, 13, 17))
                if not stable:
                    raise
                if not use_native:
                    unavailable['row'] = 'current_row_unavailable'
        if evidence is None:
            result.update(row_status='unavailable', row=None, row_complete=False, cell_text=None)
            unavailable.setdefault('cell_text', 'current_row_unavailable')
            if sample() != first:
                C.fail('current_element_changed', 'The current editor changed during reading.')
        else:
            if evidence['sample'] != first:
                C.fail('current_row_changed', 'The current editor changed during row reading.')
            row, by_key = coverage(evidence)
            result.update(row)
            result['cell_text'] = by_key.get(col['key']) if col else None
            if result['cell_text'] is None and row['row_status'] == 'present' and col is not None:
                unavailable['cell_text'] = 'column_value_unavailable'
            if not row['row_complete']:
                unavailable['row'] = 'row_coverage_incomplete'
    else:
        # Only one current cell is observed, not the rest of the table.
        a = single_cell(reader, table, col)
        middle = sample()
        b = single_cell(reader, table, col)
        if a != b or middle != first or sample() != first:
            C.fail('current_row_changed', 'The current cell or editor changed during reading.')
        result['cell_text'] = a
        if a is None and col is not None:
            unavailable['cell_text'] = 'column_value_unavailable'
    return result, unavailable


def spreadsheet_details(reader, obj):
    def address():
        raw = reader.native(G.GET_CURRENT_AREA_ADDRESS, obj)
        text = N.scalar(raw, G.GET_CURRENT_AREA_ADDRESS, obj['key'], obj.get('type'))
        return text if reader.S._document_cell(text) or reader.S._document_span(text) else None
    area = reader.optional(address)
    editing = reader.optional(lambda: reader.flag(obj, G.CURRENT_MODE_IS_EDIT_FIELD))
    text = None
    if area:
        single = ':' not in area
        if not single and O.available(reader.S, reader.c, G.INCLUDED_IN_MERGED_AREA):
            anchor = area.split(':', 1)[0]
            merged = reader.optional(lambda: reader.area(obj, G.INCLUDED_IN_MERGED_AREA, anchor))
            single = merged is not None and merged.replace(' ', '').upper() == area.replace(' ', '').upper()
        if single:
            def read():
                guid = G.GET_AREA_TEXT if O.available(reader.S, reader.c, G.GET_AREA_TEXT) else G.GET_CURRENT_AREA_TEXT
                raw = reader.native(guid, obj, middle=b'\xe1\x81')
                recognized, value = tc1c.decode_area_text_result(raw, None)
                return value if recognized else None
            text = reader.optional(read)
    if reader.optional(address) != area or reader.optional(lambda: reader.flag(obj, G.CURRENT_MODE_IS_EDIT_FIELD)) != editing:
        C.fail('current_element_changed', 'The current document area or editor changed during reading.')
    return dict(current_area=area, editing=editing, area_text=text)


def read_focus(S, client, key, handle, *, include_row=False):
    try:
        with O.observing(S, client, 'get_current_element') as reader:
            form = reader.lookup(key, handle)
            reader.require_current_form(form)
            focus = current(reader, form)
            if focus is None:
                reader.verify()
                verify_current(reader, form, None)
                return dict(ok=True, item=[], current_status='none', details={}, complete=True)
            table_key = focus['key'] if focus.get('class') == 'Table' else S._table_owner(focus['key'])
            if table_key:
                table = reader.nodes.get(table_key)
                if not table or table.get('class') != 'Table':
                    C.fail('current_element_changed', 'The table of the focused element could not be established.')
                details, unavailable = table_details(reader, form, focus, table, include_row)
            else:
                document = focus
                if focus.get('class') == 'MoxelEditField':
                    document = reader.nodes.get(S._collection_parent(focus['key']))
                if document and document.get('type') == 'SpreadsheetDocumentField':
                    details = spreadsheet_details(reader, document)
                else:
                    details = field_details(reader, focus)
                    if field_details(reader, focus) != details:
                        C.fail('current_element_changed', 'The focused field values changed during reading.')
                unavailable = {k: 'value_unavailable' for k, v in details.items() if v is None}
                if focus.get('class') in ('EditField', 'Additional') and focus.get('type') is None:
                    unavailable['type'] = 'element_kind_unavailable'
            reader.verify()
            verify_current(reader, form, focus)
            result = dict(ok=True, item=[focus], details=details, complete=not unavailable)
            if unavailable:
                result['unavailable'] = unavailable
            return result
    except (C.Failure, _snapshots.Failure, E.Failure, _refs.RefError, tc1c.OperationError,
            OSError, RuntimeError, ValueError, B.Failure) as exc:
        return O.failure(exc, item=[], current_status='unavailable', complete=False)
