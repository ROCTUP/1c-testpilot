"""Strict compositions for dependent fields, row selection, and unchanged values."""
import math
import time
from contextlib import nullcontext

from pydantic import TypeAdapter, ValidationError

import _field_batches as B
import _row_search as Q
import _selection_proof as P
import _value_selection as V


def strict_fields(entries, key, skip):
    return bool(key is not None or skip or any(isinstance(e := B.plain(v), dict) and
        ('name' in e or isinstance(B.plain(e.get('select')), dict) and V.advanced(B.plain(e['select'])))
        for v in entries or []))


def strict_rows(cells, skip, conditions=None):
    return conditions is not None or bool(skip) or any(
        isinstance(e := B.plain(v), dict) and 'select' in e for v in cells or [])


def validate_entries(entries, *, strict=True):
    if strict:
        for index, entry in enumerate(entries):
            select = entry.get('select')
            if select and select.get('match') is not None and not select.get('expected'):
                raise B.Failure('invalid_selection', 'Every match selection in this batch requires expected.', index)


def row_limit(max_rows):
    if type(max_rows) is not int or not 1 <= max_rows <= 10000:
        raise B.Failure('invalid_row_limit', 'max_rows must be an integer from 1 to 10000.')


def validate_skip(skip):
    if type(skip) is not bool:
        raise B.Failure('invalid_batch', 'skip_unchanged must be boolean.')


def field_kind(S, obj, entry, form):
    if (obj.get('class') != 'EditField' or obj.get('type') != ('CheckBoxField' if 'checked' in entry else 'InputField')
            or B.owner(S, obj['key']) != form or S._table_owner(obj['key'])):
        raise B.Failure('unsupported_element_type', 'Use an input field or checkbox of the addressed form.')
    return {**obj, **entry}


def current_form(S, c, form, window):
    S._cell_window(c, window)
    B.live(S, c, form)


def resolve_named(S, c, form, window, entry, timeout):
    end = time.monotonic() + timeout
    attempted = False
    while True:
        if attempted and time.monotonic() >= end:
            raise B.Failure('field_not_found', 'The field did not appear on the addressed form before field_timeout.')
        with V.budget(c, max(0., end - time.monotonic())) if timeout else nullcontext():
            current_form(S, c, form, window)
            # Only a successfully enumerated structure establishes absence.
            objects = S._search_objects(c, form['key'], strict=True)
        candidates = [o for o in objects if o.get('name') == entry['name']
                      and o.get('class') == 'EditField' and B.owner(S, o['key']) == form['key']
                      and not S._table_owner(o['key'])]
        if len(candidates) > 1:
            raise B.Failure('ambiguous_field', 'Several fields have the exact technical name.')
        if candidates:
            return field_kind(S, candidates[0], entry, form['key'])
        attempted = True
        if time.monotonic() >= end:
            raise B.Failure('field_not_found', 'The field did not appear on the addressed form before field_timeout.')
        time.sleep(min(.1, max(0, end - time.monotonic())))


def remember_item(out, obj, item):
    item['name'] = obj.get('name')


def selected(S, c, obj, item):
    token = V.STRICT.set(True)
    try:
        action = S.tc_select_values if multi_entry(obj) else S.tc_select_value
        result = action(obj['key'], obj['handle'], **obj['select'])
    finally:
        V.STRICT.reset(token)
    item['selection'] = result
    # Expose the owned dialog's original source even when the outer target is
    # a table/form, so an agent can continue the selection explicitly.
    if not result.get('ok'):
        raise B.Failure(result.get('code', 'selection_failed'), result.get('error', 'Selection stopped.'))
    if multi_entry(obj):
        if result.get('verified') is not True or result.get('verification')!='structured_values' or not isinstance(result.get('values_after'),list):
            raise B.Failure('value_not_confirmed','The separate accepted list values are not confirmed.')
        return result
    if result.get('accepted_value_verified') is not True:
        if not (obj['select'].get('text') is not None and result.get('accepted_value_verified') is None
                and result.get('verification') == 'numeric_equivalent'):
            raise B.Failure('value_not_confirmed', 'The requested selection is not confirmed.')
    return result


def multi_entry(obj):
    return isinstance(obj.get('select'),dict) and 'values' in obj['select']


def verify_list(S,c,obj,item,*,guard=None):
    from _multi_value_selection import verify_accepted
    try:
        actual=verify_accepted(S,c,obj,item['selection']['values_after'],guard)
    except B.Failure as exc:
        if exc.code=='value_not_confirmed':
            item.update(exc.details,status='not_confirmed',verified=False)
        raise
    status='skipped' if item.get('status')=='skipped' else 'completed'
    item.update(values_after=actual,verified=True,verification='structured_values',status=status)


def list_status(item,skip,completed):
    selection=item['selection']
    if skip and selection.get('changed') is False and selection.get('selection_sent') is False:
        item['changed']=False
        return 'skipped'
    return completed


def batch_seconds(action,args):
    rows = ([B.plain(v).get('cells',[]) for v in args.get('rows') or [] if isinstance(B.plain(v),dict)]
            if action=='add_rows' else [args.get('entries' if action=='set_fields' else 'cells') or []])
    seconds=180.
    for row in rows:
        for v in row if isinstance(row,list) else ():
            e=B.plain(v)
            s=B.plain(e.get('select')) if isinstance(e,dict) else None
            if isinstance(s,dict):
                t=s.get('timeout',180)
                if type(t) in (int,float) and math.isfinite(t) and 0<t<=3600:
                    seconds+=t
    return seconds


def new_batch(S,c,action,args,operation):
    if not S._minor_ui.new_selection(action,args):
        return operation()
    # The existing per-selection budget remains in force, in one transport
    # scope whose total deadline also includes the admitted request's queue.
    def work(scope):
        pending=B.STRICT_PENDING.set(True)
        try:
            with P.clean_lists_scope(scope):
                return operation()
        finally:
            B.STRICT_PENDING.reset(pending)
    return S._minor_ui.composed(S,c,action,args,work,seconds=batch_seconds(action,args))


def verify_selected(S, item, obj, actual, presentation=None, *, cell=False):
    result = item['selection']
    expected = obj['select'].get('expected')
    wanted = expected if expected is not None else obj['select'].get('text', obj['select'].get('value'))
    accepted = result.get('presentation')
    if not isinstance(accepted, str) or result.get('accepted_value_verified') is False:
        raise B.Failure('value_not_confirmed', 'The requested value was not confirmed.')
    typed = obj['select'].get('text') is not None
    if cell and typed:
        verified = actual == accepted
        if not verified and S._numeric_equivalent(actual, accepted):
            verified = None
    elif cell:
        verified = actual == accepted or actual == result.get('value_after')
    else:
        verified = presentation == accepted and actual == result.get('value_after')
    if verified is False:
        item.update(value_after=actual, verified=False, verification='unconfirmed')
        raise B.Failure('value_not_confirmed', 'The accepted selection changed after filling.')
    # An exact selected item may have a display label different from its
    # accepted presentation; the selector has already confirmed that relation.
    if result.get('accepted_value_verified') is None:
        if not (wanted is not None and S._numeric_equivalent(wanted, accepted)):
            raise B.Failure('value_not_confirmed', 'The accepted value is unconfirmed.')
        verified = None
    item.update(value_after=actual, verified=verified, verification='selected_value_unchanged')
    if presentation is not None:
        item['presentation'] = presentation


def verify(S, item, obj, actual, presentation=None, *, cell=False):
    if item.get('status') == 'skipped' and 'text' in obj:
        valid = actual == obj['text'] and (cell or presentation == obj['text'])
        item.update(value_after=actual, verified=valid, verification='exact' if valid else 'unconfirmed')
        if not cell:
            item['presentation'] = presentation
        if not valid:
            raise B.Failure('value_not_confirmed', 'The skipped accepted value changed.')
    elif 'select' in obj:
        verify_selected(S, item, obj, actual, presentation, cell=cell)
    else:
        B.checked(S, item, obj, actual, presentation)
    if item.get('status') != 'skipped':
        item['status'] = 'completed'
    else:
        item['changed'] = False


def final_check(S, out, item, obj, actual, presentation=None, *, cell=False):
    try:
        verify(S, item, obj, actual, presentation, cell=cell)
    except B.Failure as exc:
        if exc.code != 'value_not_confirmed':
            raise
        item.update(status='not_confirmed', verified=False)
        out['final_verified'] = False
        return
    if item['verified'] is None and out['final_verified'] is True:
        out['final_verified'] = None
    if not cell:
        from _action_observation import written_value
        if item['verified'] is True:
            written_value(S._state.get('client'), 'set_fields', obj, text=actual, presentation=presentation)
        else:
            written_value(S._state.get('client'), 'set_fields', obj)


def final_result(out):
    out['ok'] = out['final_verified'] is not False
    if not out['ok']:
        out.update(code='final_values_not_confirmed',
                   error='Some values changed after filling. Inspect results before continuing.')


def stop(out, exc, item=None):
    detail = B.error(exc)
    out.update(detail, ok=False, final_verified=False if item is None and detail.get('code')=='value_not_confirmed' else None)
    if item is not None:
        item.update(status='stopped', **detail)
        out['stopped_at'] = item['index']


def form_write(S, c, entries, key, handle, skip, field_timeout):
    out = dict(ok=False, results=[], completed=0, skipped=0, final_verified=None)
    item = None
    try:
        validate_skip(skip)
        if type(field_timeout) not in (int, float) or not math.isfinite(field_timeout) or not 0 <= field_timeout <= 3600:
            raise B.Failure('invalid_timeout', 'field_timeout must be between 0 and 3600 seconds.')
        entries = B.bounded(entries, ['key', 'handle', 'text'], allow_select=True, allow_name=True)
        validate_entries(entries)
        if key is None and any('name' in e for e in entries):
            raise B.Failure('form_required', 'Supply the form ref when entries use name.')
        if not key:
            key = B.owner(S, entries[0]['key'])
            form = S._ref_live_object(c, key)
        else:
            form = B.live(S, c, dict(key=key, handle=handle))
        if not form or form.get('class') != 'ManagedForm':
            raise B.Failure('form_unavailable', 'Address one managed form.')
        window = S._cell_window(c)
        if S._collection_parent(form['key']) != window:
            raise B.Failure('form_not_active', 'Activate the addressed form before filling it.')
        new=any(multi_entry(e) or e.get('select',{}).get('search_in_choice') is True for e in entries)
        if new:P.ensure_selection_pending(S,c,form)
        B.ensure_area_pending(S, c, form['key'])
        B.ensure_pending(S, c, None)
        explicit = {}
        names = set()
        for index, entry in enumerate(entries):
            if 'name' in entry:
                name = entry['name']
            else:
                obj = field_kind(S, B.live(S, c, entry), entry, form['key'])
                name = obj['name']
                explicit[index] = obj
            if name in names:
                raise B.Failure('duplicate_target', 'Each field may appear only once.', index)
            names.add(name)
        P.ensure_clean_form(S,c,form,spreadsheet=new,documents=new)
        S._action_observation.prepare(c, 'set_fields')
        out['results'] = [dict(index=i, name=e.get('name') or explicit[i]['name'], status='not_executed')
                          for i, e in enumerate(entries)]
        resolved = dict(explicit)
        with P.form_write_focus(S, c, form, enabled=any(e.get('text') for e in entries[:-1])) as focus:
            for index, (entry, item) in enumerate(zip(entries, out['results'])):
                previous_focus = focus.snapshot if focus is not None else None
                item['status'] = 'checking'
                timeout = entry.get('select', {}).get('timeout')
                with V.budget(c, timeout) if timeout is not None else nullcontext():
                    current_form(S, c, form, window)
                    obj = resolve_named(S, c, form, window, entry, field_timeout) if 'name' in entry else explicit[index]
                    B.live(S, c, obj)
                    resolved[index] = obj
                    S._cell_ready(c, obj['key'], obj['handle'])
                    before, presentation = B.field_value(S, c, obj)
                    item['value_before'] = before
                    pending = S._check_pending_text_input(c)
                    if pending:
                        B.require_result(pending)
                    B.ensure_pending(S, c, None)
                    P.ensure_clean_form(S,c,form,spreadsheet=new,documents=new)
                    if skip and 'text' in obj and (presentation == obj['text'] and before == presentation):
                        if B.read_property(S, c, obj, 'edit_text') == presentation:
                            item.update(status='skipped', verified=True, value_after=before, verification='exact')
                    if item['status'] != 'skipped':
                        item['status'] = 'attempted'
                        if 'select' in obj:
                            selected(S, c, obj, item)
                        elif 'checked' in obj:
                            B.apply_checkbox(S, c, obj)
                        else:
                            result = P.input_form_text(S, c, obj, has_more=index + 1 < len(entries))
                            B.require_result(result)
                            if obj['text'] and result.get('edit_finished') is not True:
                                # Never resolve a later name early merely to leave this field.
                                peer = next((o for i, o in resolved.items() if i != index), None)
                                if not peer or not B.finish_known_field(S, c, obj, peer, window):
                                    raise B.Failure('input_pending', 'The field input did not finish. Inspect the current editor.')
                    current_form(S, c, form, window)
                    if multi_entry(obj):
                        item.update(values_after=item['selection']['values_after'],verified=True,verification='structured_values',
                                    status=list_status(item,skip,'completed'))
                    else:
                        actual, presentation = B.field_value(S, c, obj)
                        verify(S, item, obj, actual, presentation)
                    out['completed'] += 1
                    if item['status'] == 'skipped':
                        out['skipped'] += 1
                if focus is not None and focus.snapshot is previous_focus:
                    focus.snapshot = None
        item = None
        out['final_verified'] = True
        for index, entry in enumerate(entries):
            current_form(S, c, form, window)
            obj = resolve_named(S, c, form, window, entry, 0) if 'name' in entry else explicit[index]
            B.live(S, c, obj)
            result = out['results'][index]
            if multi_entry(obj):
                verify_list(S,c,obj,result)
            else:
                actual, presentation = B.field_value(S, c, obj)
                final_check(S, out, result, obj, actual, presentation)
        # Opening another list can run an application handler. Repeat a
        # bounded final sweep when several structured witnesses are involved.
        if any(multi_entry(e) for e in entries):
            last=max(i for i,e in enumerate(entries) if multi_entry(e))
            for index,entry in enumerate(entries):
                obj=resolve_named(S,c,form,window,entry,0) if 'name' in entry else explicit[index]
                result=out['results'][index]
                if multi_entry(obj):
                    if index!=last:verify_list(S,c,obj,result)
            # All scalar readback follows the last list-editor interaction.
            for index,entry in enumerate(entries):
                obj=resolve_named(S,c,form,window,entry,0) if 'name' in entry else explicit[index]
                if not multi_entry(obj):
                    final_check(S,out,out['results'][index],obj,*B.field_value(S,c,obj))
        final_result(out)
    except Exception as exc:
        stop(out, exc, item)
    return out


def current_mode(S, c, table):
    return S._cell_flag(c, S.G.CURRENT_MODE_IS_EDIT, **P.address(table))


def condition_rows(S, c, table, window, conditions, case_sensitive, max_rows, objects, skip, out):
    conditions = TypeAdapter(Q.Conditions).validate_python(conditions)
    columns = P.columns_for(S, c, table)
    bounded=any(multi_entry(o) or o.get('select',{}).get('search_in_choice') is True for o in objects)
    if bounded:
        from _choice_scan import read
        reader,evidence=read(S,c,table,max_rows)
        rows=evidence.rows
    else:
        rows = P.scan(S, c, table, window, max_rows)
    P.check_columns(rows, columns, [condition.column for condition in conditions])
    matches = [row for row in rows if Q.matches_row(row, conditions, case_sensitive)]
    out.update(complete=True, scope='selectable_rows', match_count=len(matches))
    if len(matches) != 1:
        raise B.Failure('ambiguous_row' if matches else 'row_not_found', 'Conditions must identify exactly one selectable row.')
    wanted = matches[0]
    if bounded:
        reader.position(evidence,wanted)
    else:
        P.position(S, c, table, window, rows, wanted, columns)
    titles = [condition.column for condition in conditions]
    if P.map_current(S, c, table, columns, titles,**({'exact_receiver':True} if bounded else {})) != {title: wanted[title] for title in titles}:
        raise B.Failure('row_changed', 'The positioned row no longer satisfies the original conditions.')
    changing = {obj['name'] for obj in objects
                if not (skip and 'text' in obj and obj.get('title') in wanted
                        and wanted[obj['title']] == obj['text'])}
    guard = P.guard_for(S, c, table, window, rows, wanted, columns, changing,exact_receiver=bounded)
    out.update(matched_row={k: wanted[k] for k in set(guard.witness) | {q.column for q in conditions}}, row_verification=guard.method)
    return guard


def cell_value(S, c, table, obj):
    if multi_entry(obj):
        from _multi_value_selection import filter_value_column
        if filter_value_column(S,c,table,obj):
            return P.current_cell(S,c,table,obj['name'],exact_receiver=True)
    P.require_column(S, table, obj)
    v = P.current_cell(S, c, table, obj['name'])
    if v is None and obj.get('title'):
        columns = P.columns_for(S, c, table)
        if obj['title'] in columns:
            v = P.map_current(S, c, table, columns, [obj['title']]).get(obj['title'])
    return v


def accepted_readback(S,c,table,obj,window,guard):
    actual=cell_value(S,c,table,obj)
    if actual is None and obj.get('text')=='' and B.empty_cell(
            S,c,table['key'],table['handle'],obj,window,row_guard=guard):
        return ''
    return actual


def accepted_cell(S, c, table, obj, displayed, editing):
    if displayed != obj['text']:
        return False
    if not editing:
        return True
    current = S.tc_get_current_item(**P.address(table))
    if not current.get('ok') or len(current.get('item', [])) != 1:
        return False
    if current['item'][0]['key'] != obj['key']:
        return True
    return (B.read_property(S, c, obj, 'presentation') == displayed and
            B.read_property(S, c, obj, 'edit_text') == displayed and
            S.tc_drop_list_is_open(**P.address(obj)).get('open') is False)


def row_write(S, c, key, handle, cells, conditions, case_sensitive, max_rows, skip, *, guard=None):
    out = dict(ok=False, target=key, results=[], completed=0, skipped=0, final_verified=None, edit_finished=None)
    item = None
    token = None
    try:
        validate_skip(skip)
        row_limit(max_rows)
        if type(case_sensitive) is not bool:
            raise B.Failure('invalid_search', 'case_sensitive must be boolean.')
        cells = B.bounded(cells, ['column', 'text'], allow_select=True)
        validate_entries(cells)
        if conditions is not None:
            try:
                conditions = TypeAdapter(Q.Conditions).validate_python(conditions)
            except ValidationError as exc:
                raise B.Failure('invalid_search', 'conditions requires a nonempty list of {column, text, match}.') from exc
        table = B.live(S, c, dict(key=key, handle=handle))
        if table.get('class') != 'Table':
            raise B.Failure('invalid_table', 'Address a table.')
        objects = B.row_objects(S, c, key, cells)
        special=None
        for obj in objects:
            if multi_entry(obj):
                from _multi_value_selection import filter_value_column
                if filter_value_column(S,c,table,obj):
                    special=obj
                    continue
            P.require_column(S, table, obj)
        window = S._cell_window(c)
        if S._collection_parent(B.owner(S, key)) != window:
            raise B.Failure('form_not_active', 'Activate the owning form.')
        new=S._minor_ui.new_selection('set_row_values',dict(cells=cells))
        if new and guard is None:
            form_obj=S._ref_live_object(c,B.owner(S,key))
            if not form_obj:
                raise B.Failure('form_unavailable','The source form is unavailable.')
            P.ensure_selection_pending(S,c,form_obj)
        B.ensure_area_pending(S, c, B.owner(S, key))
        B.ensure_pending(S, c, None)
        if guard is None:
            form_obj = S._ref_live_object(c, B.owner(S, key))
            if not form_obj:
                raise B.Failure('form_unavailable', 'The source form is unavailable.')
            P.ensure_clean_form(S,c,form_obj,spreadsheet=new,documents=new)
        S._cell_ready(c, key, handle)
        B.require_result(S._table_page_error(c, key, strict=True) or {'ok':True})
        mode = current_mode(S, c, table)
        out['edit_finished'] = None if mode is None else not mode
        if mode is not (guard is not None):
            raise B.Failure('row_edit_pending', 'Finish the caller-owned row editor before this batch.')
        changing = {obj['name'] for obj in objects}
        recorded=P.REPLAY_ROW.get()
        if recorded is not None:
            if recorded.c is not c or recorded.table['key']!=key:
                raise B.Failure('current_row_changed','The recorded row guard belongs to another table.')
            recorded.check()
        out['results'] = [dict(index=i, name=obj['name'], status='not_executed') for i, obj in enumerate(objects)]
        if conditions is not None:
            if special:
                raise B.Failure('row_identity_unavailable','Position the standard filter row explicitly before filling its list value.')
            out['complete'] = False
            guard = condition_rows(S, c, table, window, conditions, case_sensitive, max_rows, objects, skip, out)
        # An all-skipped operation outside an editor needs no navigation.
        pre_skips = set()
        if skip:
            for index, obj in enumerate(objects):
                S._cell_ready(c, obj['key'], obj['handle'])
                if 'text' in obj and accepted_cell(S, c, table, obj, cell_value(S, c, table, obj), mode):
                    pre_skips.add(index)
                elif 'checked' in obj and B.checkbox_state(cell_value(S, c, table, obj)) == obj['checked']:
                    pre_skips.add(index)
            if not mode and len(pre_skips) == len(objects):
                for obj, item in zip(objects, out['results']):
                    actual = cell_value(S, c, table, obj)
                    item.update(status='skipped', value_before=actual, changed=False)
                    verify(S, item, obj, actual, cell=True)
                    if item['verified'] is not True:
                        raise B.Failure('value_not_confirmed', 'An already satisfied value changed.')
                item = None
                out.update(ok=True, final_verified=True, skipped=len(objects), completed=len(objects))
                return out
        if guard is None:
            changing = {obj['name'] for i, obj in enumerate(objects) if i not in pre_skips}
            if recorded is not None:
                guard=recorded
                guard.check()
            elif special:
                from _multi_value_selection import Source,filter_guard
                source=Source(S,c,S.tc1c.UI_COMPOSITION.get(),**P.address(special),opts=dict(max_rows=max_rows))
                guard=filter_guard(source,changing)
            elif S._minor_ui.new_selection('set_row_values',dict(cells=cells)):
                guard=P.current_guard(S,c,table,window,max_rows,changing,bounded=True)
            else:
                guard = P.current_guard(S, c, table, window, max_rows, changing)
        P.capture_row(guard,changing={obj['name'] for obj in objects})
        out['row_verification'] = guard.method
        token = P.ROW.set(guard)
        editing = mode
        direct_checks = not editing and guard.identity is not None and all('checked' in o for o in objects)
        for index, (obj, item) in enumerate(zip(objects, out['results'])):
            timeout = obj.get('select', {}).get('timeout')
            with V.budget(c, timeout) if timeout is not None else nullcontext():
                item['status'] = 'checking'
                guard.check()
                B.live(S, c, obj)
                S._cell_ready(c, obj['key'], obj['handle'])
                before = cell_value(S, c, table, obj)
                item['value_before'] = before
                # Never skip a cell on a stale pre-read or the active edit buffer.
                can_skip = (skip and 'text' in obj and (not editing or index in pre_skips)
                            and accepted_cell(S, c, table, obj, before, editing))
                if skip and 'checked' in obj and B.checkbox_state(before) == obj['checked']:
                    can_skip = True
                if can_skip:
                    item.update(status='skipped', verified=True, value_after=before, changed=False)
                    out['skipped'] += 1
                    out['completed'] += 1
                    continue
                item['status'] = 'attempted'
                if not multi_entry(obj):
                    B.require_result(S.tc_activate(obj['key'], obj['handle']))
                    guard.check()
                    now = current_mode(S, c, table)
                    if not editing and now is False and not direct_checks:
                        B.require_result(S.tc_change_row(key, handle))
                        editing = True
                    elif now is True:
                        editing = True
                        direct_checks = False
                    elif now is not False or editing:
                        raise B.Failure('row_edit_interrupted', 'Row editing changed during activation.')
                    guard.check()
                    if not B.current_column_mode(S, c, key, handle, obj['key'], window, out) and not direct_checks:
                        raise B.Failure('row_edit_interrupted', 'The source editor did not become current.')
                if 'select' in obj:
                    selected(S, c, obj, item)
                elif 'checked' in obj:
                    B.apply_checkbox(S, c, obj)
                else:
                    B.require_result(S.tc_input_text(obj['key'], obj['text'], obj['handle']))
                guard.check()
                if B.current_column_mode(S, c, key, handle, obj['key'], window, out):
                    editing = True
                    direct_checks = False
                elif not direct_checks:
                    raise B.Failure('row_edit_interrupted', 'The source row editor was interrupted.')
                if multi_entry(obj):
                    item.update(values_after=item['selection']['values_after'],verified=True,verification='structured_values')
                    item['status']=list_status(item,skip,'entered')
                    if item['status']=='skipped':
                        out['skipped']+=1
                else:
                    actual = B.read_property(S, c, obj, 'text' if 'checked' in obj else 'edit_text')
                    presentation = B.read_property(S, c, obj, 'presentation') if 'select' in obj else None
                    verify(S, item, obj, actual, presentation)
                    item['status'] = 'entered'
                out['completed'] += 1
        item = None
        guard.check()
        if editing:
            out['edit_finished'] = None
            B.require_result(S.tc_end_edit_row(key, handle))
        guard.check()
        if current_mode(S, c, table) is not False:
            raise B.Failure('row_edit_pending', 'The row is still editing.')
        out['edit_finished'] = True
        out['final_verified'] = True
        for obj, result in zip(objects, out['results']):
            guard.check()
            if multi_entry(obj):
                verify_list(S,c,obj,result,guard=guard)
                continue
            actual = accepted_readback(S,c,table,obj,window,guard)
            final_check(S, out, result, obj, actual, cell=True)
        if any(multi_entry(o) for o in objects):
            last=max(i for i,o in enumerate(objects) if multi_entry(o))
            for index,(obj,result) in enumerate(zip(objects,out['results'])):
                guard.check()
                if multi_entry(obj) and index!=last:
                    verify_list(S,c,obj,result,guard=guard)
            for obj,result in zip(objects,out['results']):
                if not multi_entry(obj):
                    guard.check()
                    final_check(S,out,result,obj,accepted_readback(S,c,table,obj,window,guard),cell=True)
        guard.check()
        final_result(out)
    except Exception as exc:
        stop(out, exc, item)
    finally:
        if token is not None:
            P.ROW.reset(token)
    return out


def add_rows(S, c, key, handle, rows, max_rows, skip):
    out = dict(ok=False, target=key, results=[], completed=0, added=0, skipped=0)
    item = None
    try:
        validate_skip(skip)
        row_limit(max_rows)
        rows = [B.plain(row) for row in rows] if isinstance(rows, list) else None
        if not rows or len(rows) > B.LIMIT or any(not isinstance(r, dict) or set(r) != {'cells'} for r in rows):
            raise B.Failure('invalid_batch', 'Supply 1–100 rows, each with cells.')
        values = [B.bounded(r['cells'], ['column', 'text'], allow_select=True) for r in rows]
        if sum(map(len, values)) > 1000:
            raise B.Failure('invalid_batch', 'At most 1000 cells may be filled.')
        table = B.live(S, c, dict(key=key, handle=handle))
        window = S._cell_window(c)
        for cells in values:
            validate_entries(cells)
            for obj in B.row_objects(S, c, key, cells):
                P.require_column(S, table, obj)
        new=any(S._minor_ui.new_selection('set_row_values',dict(cells=cells)) for cells in values)
        if new:
            form_obj=S._ref_live_object(c,B.owner(S,key))
            if not form_obj:
                raise B.Failure('form_unavailable','The source form is unavailable.')
            P.ensure_selection_pending(S,c,form_obj)
        B.ensure_area_pending(S, c, B.owner(S, key))
        B.ensure_pending(S, c, None)
        if S._collection_parent(B.owner(S, key)) != window:
            raise B.Failure('form_not_active', 'Activate the owning form.')
        form_obj = S._ref_live_object(c, B.owner(S, key))
        if not form_obj:
            raise B.Failure('form_unavailable', 'The source form is unavailable.')
        P.ensure_clean_form(S,c,form_obj,spreadsheet=new,documents=new)
        out['results'] = [dict(index=i, status='not_executed', added=False) for i in range(len(values))]
        for item, cells in zip(out['results'], values):
            if current_mode(S, c, table) is not False:
                raise B.Failure('row_edit_pending', 'Finish row editing before adding a row.')
            S._cell_ready(c, key, handle)
            columns = P.columns_for(S, c, table)
            bounded=S._minor_ui.new_selection('set_row_values',dict(cells=cells))
            if bounded:
                from _choice_scan import read
                _,evidence=read(S,c,table,max_rows)
                baseline=evidence.rows
            else:
                baseline = P.scan(S, c, table, window, max_rows)
            item.update(status='adding', added=False)
            def sent(client, guid, target, kind):
                if client is c and guid == S.G.ADD_ROW and target == key:
                    item['added'] = None
            observer = S.tc1c.COMMAND_OBSERVERS.set((*S.tc1c.COMMAND_OBSERVERS.get(), sent))
            try:
                B.require_result(S.tc_table_add_row(key, handle))
            finally:
                S.tc1c.COMMAND_OBSERVERS.reset(observer)
            item['added'] = None  # Acknowledged, not yet proven to be a new row.
            S._cell_window(c, window)
            if current_mode(S, c, table) is not True:
                raise B.Failure('row_add_unconfirmed', 'Adding did not open a new row editor.')
            columns = P.columns_for(S, c, table)
            wanted = P.map_current(S, c, table, columns, columns,exact_receiver=bounded)
            # Missing data in the baseline cannot establish novelty.
            stable = set(P.stable_titles(baseline, columns))
            wanted = {k:v for k,v in wanted.items() if k in stable and all(k in row for row in baseline)}
            if not wanted or any(all(row.get(k) == v for k, v in wanted.items()) for row in baseline):
                raise B.Failure('row_add_unconfirmed', 'The current editor cannot be distinguished from pre-existing rows.')
            # The novelty proof precedes the first read of the helper identity.
            guard = P.guard_for(S, c, table, window, baseline + [wanted], wanted, columns,
                                {cell['column'] for cell in cells},exact_receiver=bounded)
            item.update(status='filling', added=True)
            out['added'] += 1
            result = row_write(S, c, key, handle, cells, None, False, max_rows, skip, guard=guard)
            item['fill'] = result
            out['skipped'] += result.get('skipped', 0)
            B.require_result(result)
            item['status'] = 'completed'
            out['completed'] += 1
        out['ok'] = True
    except Exception as exc:
        stop(out, exc, item)
    return out
