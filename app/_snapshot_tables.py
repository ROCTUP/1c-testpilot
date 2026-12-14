"""Prepare all table selections before any final form-state reads."""
import _table_reading
import _table_details
from contextvars import ContextVar

STRICT_ROWS = ContextVar('snapshot_strict_row_evidence',default=False)


def public(table):
    return {k:v for k,v in table.items() if not k.startswith('_')}


def options(include_tables, max_rows):
    if type(include_tables) is not bool:
        raise ValueError('include_tables must be a boolean.')
    if type(max_rows) is not int or not 1 <= max_rows <= 10000:
        raise ValueError('max_rows must be an integer from 1 to 10000.')
    return dict(include_tables=include_tables, max_rows=max_rows)


def target(obj):
    return {p: obj.get(p) for p in ('key', 'handle', 'name', 'title')}


def prepare(S, c, form, objects, *, before_change=None, structure=None):
    import _field_batches as batches
    from _snapshots import Failure
    tables = {o['key']: dict(target(o), status='pending', rows=None, row_count=None,
                            selection_left=False, cursor_repositioned=False,
                            row_activation_possible=False) for o in objects if o.get('class') == 'Table'}
    errors = []
    visibility = {}

    def fail(t, r):
        t['status'] = 'error'
        errors.append(dict(target(t), property='rows', code=r.get('code', 'table_read_failed'),
                           error=r.get('error') or 'The table could not be prepared for ordered reading.'))

    def checked(t, action, **kw):
        if before_change is not None and action in ('deselect_all_rows', 'goto_row', 'goto_first_row'):
            before_change(t, action)
        r = getattr(S, 'tc_' + action)(key=t['key'], handle=t['handle'], **kw)
        if not r.get('ok'):
            fail(t, r)
            return None
        return r

    # No automatic focus changes or restoration. Finishing edits is the user's decision.
    if S._window(c).get('key') != S._collection_parent(form['key']):
        raise Failure('inactive_form', 'Activate this form before including table rows.')
    # Reconcile remembered text input with the live focus, as batch writes do.
    # This only reads state; it must never finish editing or move focus itself.
    try:
        batches.ensure_area_pending(S, c, form['key'])
        batches.ensure_pending(S, c, None)
    except (batches.Failure, S._CellEditFailure) as exc:
        raise Failure('other_input_pending', 'Finish or cancel pending input before including table rows.') from exc
    native_clear = S._guid_available(c, S.G.DESELECT_ALL_ROWS)
    # Preflight every table before changing any selection.
    for t in tables.values():
        visible = checked(t, 'is_visible')
        if visible is None:
            continue
        visibility[t['key']] = visible.get('visible')
        if visible.get('visible') is False:
            t['status'] = 'skipped'
            continue
        if visible.get('visible') is not True:
            fail(t, dict(code='visibility_unavailable', error='Table visibility could not be checked.'))
            continue
        editing = checked(t, 'current_mode_is_edit')
        if editing is None or editing.get('edit_mode') is not False:
            raise Failure('row_edit_pending', 'Finish or cancel table editing before including table rows.')
        # A form snapshot cannot repair lossy native title maps by moving
        # rows after the other form state was captured.
        try:
            catalog = _table_details.discover(S,c,t['key'],nodes=[
                o for o in (structure if structure is not None else objects)
                if o['key'].startswith(t['key']+'.')])
            if catalog is not None:
                catalog.inspect_collisions()
                if catalog.collisions:
                    fail(t,dict(code='ambiguous_column',error='Repeated column titles require positional read_rows; the table is not included in a passive snapshot.'))
                t['_catalog'] = catalog
        except (AttributeError,ValueError) as exc:
            if _table_details.unsafe(c):
                raise
            fail(t,dict(code='columns_unavailable',error=str(exc)))

    for t in tables.values():
        if t['status'] != 'pending':
            continue
        if native_clear:
            checked(t, 'deselect_all_rows')
        else:
            selected = checked(t, 'get_selected_rows')
            if selected is None or not selected['rows']:
                continue
            t['row_activation_possible'] = True
            reader = _table_reading.Reader(S,c,t['key'],t['handle'],
                                          S._collection_parent(form['key']),t,
                                          before_change=(None if before_change is None else
                                                         lambda action: before_change(t,action)))
            catalog=t.get('_catalog')
            reader.catalog = catalog if catalog and catalog.nodes else None
            try:
                reader.establish_current(None,selected['rows'],complete=False)
            except S._CellEditFailure as exc:
                fail(t,dict(exc.details,error=str(exc)))
                continue
            if before_change is not None:
                before_change(t, 'goto_row')
            reduced = S.tc_goto_row(t['key'], handle=t['handle'])
            if not reduced.get('ok') and reduced.get('status_code') == 13:
                # The previously checked text did not establish a usable
                # cursor (e.g. a summary). Only the proved populated range
                # allows a fresh first-row position.
                try:
                    reader.position_first(selected['rows'],complete=False)
                except S._CellEditFailure as exc:
                    fail(t,dict(exc.details,error=str(exc)))
                    continue
            elif not reduced.get('ok'):
                fail(t, reduced)
                continue
            remaining = checked(t, 'get_selected_rows')
            if remaining is None:
                continue
            if len(remaining['rows']) > 1:
                fail(t, dict(code='selection_unavailable', error='Selection did not reduce to the current row.'))
            elif remaining['rows']:
                checked(t, 'goto_row', toggle_selection=True)

    # Later table handlers can modify earlier tables. Verify all selections before
    # selecting any rows; never normalize again during the final read phase.
    for t in tables.values():
        if t['key'] in visibility and type(visibility[t['key']]) is bool:
            r = checked(t, 'is_visible')
            if r is not None and r.get('visible') != visibility[t['key']]:
                raise Failure('snapshot_unstable', 'Table visibility changed during preparation. Retry.')
        if t['status'] != 'pending':
            continue
        r = checked(t, 'get_selected_rows')
        if r is not None and r['rows']:
            fail(t, dict(code='selection_changed', error='Selection changed during preparation. Retry the snapshot.'))
        mode = checked(t, 'current_mode_is_edit')
        if mode is not None and mode.get('edit_mode') is not False:
            raise Failure('row_edit_pending', 'Row editing started during preparation; it was left untouched.')
    if S._window(c).get('key') != S._collection_parent(form['key']):
        raise Failure('snapshot_unstable', 'The active window changed during table preparation.')
    for t in tables.values():
        if t['status'] == 'pending':
            # Earlier tables' selection handlers may have selected a row here.
            # Only a fresh empty selection proves that SelectAllRows added this row.
            before = checked(t, 'get_selected_rows')
            if before is None:
                continue
            if before['rows']:
                fail(t, dict(code='selection_changed', error='Selection changed before selecting all rows.'))
                continue
            # Even a failed command may have changed selection.
            t['selection_left'] = None
            try:
                reader = _table_reading.Reader(S, c, t['key'], t['handle'],
                                              S._collection_parent(form['key']), t,
                                              before_change=(None if before_change is None else
                                                             lambda action: before_change(t, action)))
                catalog=t.get('_catalog')
                reader.catalog = catalog if catalog and catalog.nodes else None
                rows = reader.read(None, allow_sequential=False, selection_verified_empty=True)
                t['_selection_count'] = len(rows)
                t['selection_left'] = bool(rows)
            except S._CellEditFailure as exc:
                fail(t, dict(exc.details, error=str(exc)))
    return tables, errors


def read(S, tables, max_rows, *, structure=None):
    errors = []
    for t in tables.values():
        catalog=t.pop('_catalog',None)
        expected_count = t.pop('_selection_count', None)
        if t['status'] != 'pending':
            continue
        if catalog is not None and structure is not None:
            nodes=[o for o in structure if o['key'].startswith(t['key']+'.')]
            latest=_table_details.Catalog(S,catalog.c,t['key'],nodes=nodes)
            latest.inspect_collisions()
            if latest.stamp!=catalog.stamp or latest.collisions:
                t['status']='error'
                errors.append(dict(target(t),property='rows',code='column_state_changed',
                                   error='The table columns changed or now have repeated displayed titles.'))
                continue
        token=STRICT_ROWS.set(True)
        try:
            r = S.tc_get_selected_rows(t['key'], t['handle'])
        finally:
            STRICT_ROWS.reset(token)
        if not r.get('ok') or not isinstance(r.get('rows'), list):
            t['status'] = 'error'
            errors.append(dict(target(t), property='rows', code=r.get('code', 'table_read_failed'),
                               error=r.get('error') or 'Table rows could not be read.'))
            continue
        rows = r['rows']
        if expected_count is None or len(rows) != expected_count:
            t['status'] = 'error'
            errors.append(dict(target(t), property='rows', code='selection_changed',
                               error='Table selection changed after preparation; row completeness is unknown.'))
            continue
        t.update(rows=rows[:max_rows], row_count=len(rows), selection_left=bool(rows),
                 status='read' if len(rows) <= max_rows else 'truncated')
        if t['status']=='read' and r.get('_strict_rows') is True:
            # This is the decoded observed collection, not a proof of all
            # physical rows or of display order. Never promote it to either.
            t['_row_evidence']=dict(strict_map=True,selection_origin='bulk',order_proof=False,
                                    all_coverage=False,count=len(rows))
        if len(rows) > max_rows:
            errors.append(dict(target(t), property='rows', code='table_row_limit_exceeded',
                               error='The table exceeds max_rows; its row comparison is incomplete.'))
    return errors


def summary(tables):
    return [{k: v for k, v in public(t).items() if k != 'rows'} for t in tables.values()]


def difference(old, new):
    out = []
    for key, table in new.items():
        previous = old.get(key)
        if table['status'] != 'read':
            continue
        if previous is None or previous['status'] != 'read' or previous.get('handle') != table.get('handle'):
            out.append(dict(target(table), status='observed', row_count_before=previous.get('row_count') if previous else None,
                            row_count_after=table['row_count'], cells=[], rows=table['rows']))
            continue
        cells = []
        a, b = previous['rows'], table['rows']
        for index in range(max(len(a), len(b))):
            left = a[index] if index < len(a) else {}
            right = b[index] if index < len(b) else {}
            for column in dict.fromkeys((*left, *right)):
                if (column in left) != (column in right) or left.get(column) != right.get(column):
                    cells.append(dict(row=index + 1, column=column, before=left.get(column), after=right.get(column),
                                      before_present=column in left, after_present=column in right))
        if cells or len(a) != len(b):
            out.append(dict(target(table), status='changed', row_count_before=len(a),
                            row_count_after=len(b), cells=cells, rows=None))
    return out
