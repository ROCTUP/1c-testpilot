"""Bounded field operations. Protocol primitives and connection ownership stay in server."""
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
import json
from typing import Annotated, Literal

from pydantic import (BaseModel, ConfigDict, Field, StrictStr, StrictBool, StrictInt,
                      StrictFloat, ValidationError, model_validator)

import _form_details as D

LIMIT = 100
_ROW_COLUMNS = ContextVar('testpilot_row_columns', default=None)
_NATIVE_RECORD_OWNER = ContextVar('testpilot_batch_record_owner', default=None)
STRICT_PENDING = ContextVar('testpilot_strict_pending', default=False)
FIELD_ACTIONS = {'read_fields': 'targets', 'set_fields': 'entries'}
NATIVE_PROPERTIES = ('text', 'presentation', 'edit_text', 'visible', 'enabled', 'readonly')
PROPERTIES = NATIVE_PROPERTIES + D.FIELD_PROPERTIES
SCALAR_KINDS = {'InputField', 'CheckBoxField', 'RadioButtonField', 'LabelField',
                'CalendarField', 'TrackBarField', 'ProgressBarField', 'PeriodField'}


class RefTarget(BaseModel):
    model_config = ConfigDict(extra='forbid')
    ref: StrictStr


class AddressTarget(BaseModel):
    model_config = ConfigDict(extra='forbid')
    key: StrictStr
    handle: StrictStr


class RefEntry(RefTarget):
    text: StrictStr


class AddressEntry(AddressTarget):
    text: StrictStr


class RefCheckEntry(RefTarget):
    checked: StrictBool


class AddressCheckEntry(AddressTarget):
    checked: StrictBool


class Selection(BaseModel):
    model_config = ConfigDict(extra='forbid')
    value: StrictStr | None = None
    match: dict[StrictStr, StrictStr] | None = None
    choice_table: StrictStr | None = None
    choice_column: StrictStr | None = None
    data_type: StrictStr | None = None
    expected: StrictStr | None = None
    max_rows: StrictInt = 500
    timeout: StrictInt | StrictFloat = 180
    search_text: StrictStr | None = None
    text: StrictStr | None = None
    open_create_if_missing: StrictBool = False
    search_in_choice: StrictBool = False

    @model_validator(mode='after')
    def valid_selection(self):
        from _value_selection import validate_options
        failure = validate_options(**self.model_dump())
        if failure:
            raise ValueError(failure['error'])
        return self


class MatchValue(BaseModel):
    model_config = ConfigDict(extra='forbid')
    match: dict[StrictStr,StrictStr]
    expected: StrictStr


class LiteralValue(BaseModel):
    model_config = ConfigDict(extra='forbid')
    text: StrictStr


MultiValues = Annotated[list[StrictStr | MatchValue | LiteralValue],Field(max_length=100)]


class MultiSelection(BaseModel):
    model_config = ConfigDict(extra='forbid')
    values: MultiValues
    mode: Literal['replace','add','remove'] = 'replace'
    choice_table: StrictStr | None = None
    choice_column: StrictStr | None = None
    choice_form: StrictStr | None = None
    search_in_choice: StrictBool = False
    max_rows: StrictInt = 500
    timeout: StrictInt | StrictFloat = 180

    @model_validator(mode='after')
    def valid_selection(self):
        from _multi_value_selection import public_error
        if bad := public_error(self.model_dump()):
            raise ValueError(bad['error'])
        return self


SelectionOptions = Selection | MultiSelection


class RefSelectEntry(RefTarget):
    select: SelectionOptions


class AddressSelectEntry(AddressTarget):
    select: SelectionOptions


class NameTarget(BaseModel):
    model_config = ConfigDict(extra='forbid')
    name: Annotated[StrictStr, Field(min_length=1)]


class NameEntry(NameTarget):
    text: StrictStr


class NameCheckEntry(NameTarget):
    checked: StrictBool


class NameSelectEntry(NameTarget):
    select: SelectionOptions


ColumnName = Annotated[StrictStr, Field(description='Exact column element name from discovery, not the displayed column title.')]


class CellEntry(BaseModel):
    model_config = ConfigDict(extra='forbid')
    column: ColumnName
    text: StrictStr


class CheckCellEntry(BaseModel):
    model_config = ConfigDict(extra='forbid')
    column: ColumnName
    checked: StrictBool


class SelectCellEntry(BaseModel):
    model_config = ConfigDict(extra='forbid')
    column: ColumnName
    select: SelectionOptions


Property = Literal[PROPERTIES]
CellEntries = Annotated[list[CellEntry | CheckCellEntry | SelectCellEntry], Field(min_length=1, max_length=LIMIT)]


class RowEntry(BaseModel):
    model_config = ConfigDict(extra='forbid')
    cells: CellEntries


RowEntries = Annotated[list[RowEntry], Field(min_length=1, max_length=LIMIT)]
PropertyList = Annotated[list[Property], Field(min_length=1, max_length=len(PROPERTIES))]


def public_type(name, mode):
    model = ({'targets': RefTarget, 'entries': RefEntry | RefCheckEntry | RefSelectEntry} if mode == 'id' else
             {'targets': AddressTarget, 'entries': AddressEntry | AddressCheckEntry | AddressSelectEntry})[name]
    if name == 'entries':
        model = model | NameEntry | NameCheckEntry | NameSelectEntry
    return Annotated[list[model], Field(min_length=1, max_length=LIMIT)]


def plain(value):
    return value.model_dump() if isinstance(value, BaseModel) else value


def refs(action, kw):
    """Only the two declared address arrays participate in connection selection."""
    items = kw.get(FIELD_ACTIONS.get(action, ''))
    if not isinstance(items, list):
        return []
    return [item['ref'] for value in items if isinstance(item := plain(value), dict) and 'ref' in item]


def bounded(items, fields, allow_select=False, allow_name=False):
    if not isinstance(items, list) or not 1 <= len(items) <= LIMIT:
        raise Failure('invalid_batch', f'Supply between 1 and {LIMIT} entries.')
    out = [plain(v) for v in items]
    for i, item in enumerate(out):
        if 'text' in fields and isinstance(item, dict) and len({'text', 'checked', 'select'} & item.keys()) != 1:
            raise Failure('invalid_batch', 'Each entry must supply exactly one value.', i)
        expected = set(fields)
        if allow_name and isinstance(item, dict) and 'name' in item:
            expected = {'name', 'text'}
        if isinstance(item, dict) and 'text' in expected and 'checked' in item:
            expected = (expected - {'text'}) | {'checked'}
        if allow_select and isinstance(item, dict) and 'select' in item:
            expected = (expected - {'text'}) | {'select'}
        if (not isinstance(item, dict) or set(item) != expected
                or any(type(item[k]) is not (bool if k == 'checked' else str) for k in expected if k != 'select')):
            message = ('Each entry must contain ' + ', '.join(k for k in fields if k != 'text') +
                       ' and exactly one value: text (string), checked (boolean)' +
                       (', or select (selection options).' if allow_select else '.')) if 'text' in fields else (
                       'Each entry must contain exactly: ' + ', '.join(fields) + '.')
            raise Failure('invalid_batch', message, i)
        if 'select' in expected:
            try:
                data = plain(item['select'])
                selection = (MultiSelection if isinstance(data,dict) and 'values' in data else Selection).model_validate(data)
            except ValidationError as exc:
                raise Failure('invalid_batch', 'Invalid select options: ' + str(exc), i) from exc
            options = selection.model_dump(exclude_none=True)
            for flag in ('open_create_if_missing','search_in_choice'):
                if not options.get(flag):
                    options.pop(flag,None)
            out[i] = {**item, 'select': options}
        if 'name' in expected and not item['name']:
            raise Failure('invalid_batch', 'Use a nonempty exact field name.', i)
    return out


def resolve_arguments(S, action, kw):
    slot = FIELD_ACTIONS[action]
    if slot not in kw:
        return kw  # The ordinary signature check reports a missing argument.
    id_mode = S._address_mode() == 'id'
    names = ['ref'] if id_mode else ['key', 'handle']
    if action == 'set_fields': names.append('text')
    entries = bounded(kw[slot], names, allow_select=action == 'set_fields', allow_name=action == 'set_fields')
    registry = S._refs.for_client(S._need()) if id_mode else None
    strict=S._element_observation.enhanced(action,kw) or S._minor_ui.new_selection(action,kw)
    resolved = []
    # Resolve every reference before live enumeration can evict entries in a small registry.
    for entry in entries:
        if 'name' in entry:
            pass
        elif id_mode:
            key, handle = registry.resolve(entry['ref'])
            if strict:
                if not handle:
                    raise S._refs.RefError('ref_unavailable','Find the element again; its original handle is required.')
                S._element_observation.witness_original(S,key,handle,registry._lineage.get(key,()))
            entry = {'key': key, 'handle': handle, **{k: entry[k] for k in ('text', 'checked', 'select') if k in entry}}
        else:
            S._response.check_ref_args(entry)
        resolved.append(entry)
    return {**kw, slot: resolved}


class Failure(Exception):
    def __init__(self, code, message, index=None, details=None):
        super().__init__(message)
        self.code, self.index = code, index
        self.details = details or {}


def error(exc):
    if isinstance(exc, Failure):
        return {**exc.details, 'code': exc.code, 'error': str(exc), **({'index': exc.index} if exc.index is not None else {})}
    if hasattr(exc, 'result') and callable(exc.result):
        r = exc.result()
        return {k: r[k] for k in ('code', 'error', 'status_code') if k in r}
    if isinstance(exc, (TimeoutError, OSError, ConnectionError)):
        return {'code': 'batch_interrupted', 'error': 'The client response was interrupted. Inspect the connection before continuing.'}
    if hasattr(exc, 'details'):
        return {'code': exc.details.get('code', 'batch_stopped'), 'error': str(exc),
                **{k: exc.details[k] for k in ('property', 'readonly', 'visible', 'enabled',
                                              'column', 'suggested_columns') if k in exc.details}}
    return {'code': 'batch_stopped', 'error': str(exc)}


def owner(S, key):
    while key and S._key_class(key) != 'ManagedForm':
        key = S._collection_parent(key)
    return key


def native_owner(S, key):
    while key and S._key_class(key) not in ('ManagedForm', 'UnmanagedForm'):
        key = S._collection_parent(key)
    return key


def clear_pending(c):
    c._pending_text_input = c._pending_text_value = c._pending_text_choice = c._pending_text_owner = None


def strict_children(S, c, key):
    r = S._read_children(c, key)
    if not r.get('ok'):
        raise Failure('input_state_unavailable', 'The open window/form collection could not be read.')
    return S._form_observation.decode_structure(r['raw'], key)


def remember_native_owner(S, c, key, handle):
    form = native_owner(S, key)
    if not form or S._key_class(form) != 'UnmanagedForm':
        c._pending_text_owner = None
        return
    window = S._collection_parent(form)
    # Install the unresolved witness first: a failed observation must never
    # release the accepted input, even on a LabelField without a text buffer.
    witness = dict(key=key, handle=handle, form=form, window=window,
                   form_handle=None, window_handle=None, session=getattr(c, 'sess', None))
    c._pending_text_owner = witness
    with observations(c):
        roots = strict_children(S, c, None)
        w = next((o for o in roots if o.get('key') == window), None)
        if not w or not w.get('handle'):
            return
        f = next((o for o in strict_children(S, c, window) if o.get('key') == form), None)
        if f and f.get('handle'):
            witness.update(form_handle=f['handle'], window_handle=w['handle'])


def native_pending_closed(S, c):
    witness = getattr(c, '_pending_text_owner', None)
    if (not witness or witness['key'] != getattr(c, '_pending_text_input', None)
            or not witness['form_handle'] or not witness['window_handle']
            or witness['session'] != getattr(c, 'sess', None)):
        return False
    with observations(c):
        roots = strict_children(S, c, None)
        window = next((o for o in roots if o.get('key') == witness['window']), None)
        if window is None:
            return True
        if window.get('handle') != witness['window_handle']:
            return False
        # If the address was reused we do not infer anything about the old
        # editor from the replacement's remembered focus or accepted value.
        return not any(o.get('key') == witness['form'] for o in strict_children(S, c, witness['window']))


def live(S, c, entry):
    S.tc1c.validate_address(entry['key'], entry['handle'])
    obj = S._ref_live_object(c, entry['key'])
    if not obj or not entry['handle'] or (obj.get('handle') or '').lower() != entry['handle'].lower():
        raise Failure('ref_unavailable', 'The element is no longer available. Find it again.')
    return obj


def targets(S, c, entries, writing=False):
    entries = bounded(entries, ['key', 'handle', 'text'] if writing else ['key', 'handle'], allow_select=writing)
    seen, forms, objects = set(), set(), []
    for i, item in enumerate(entries):
        S.tc1c.validate_address(item['key'], item['handle'])
        if item['key'] in seen:
            raise Failure('duplicate_target', 'Each element may appear only once.', i)
        seen.add(item['key'])
    for i, item in enumerate(entries):
        obj = live(S, c, item)
        if obj.get('class') != 'EditField':
            raise Failure('unsupported_element_type', 'This action requires form fields.', i)
        expected_kind = 'CheckBoxField' if 'checked' in item else 'InputField'
        if writing and (obj.get('type') != expected_kind or S._table_owner(item['key'])):
            raise Failure('unsupported_element_type', 'Use text or select for input fields, checked for checkboxes; table cells use set_row_values.', i)
        form = owner(S, item['key'])
        if not form:
            raise Failure('form_unavailable', 'The owning managed form could not be identified.', i)
        forms.add(form)
        objects.append({**obj, **item})
    if len(forms) != 1:
        raise Failure('form_mismatch', 'All fields must belong to one form.')
    return objects, next(iter(forms))


@contextmanager
def observations(c):
    track = getattr(c, '_track', None)
    c._track = None
    try:
        yield
    finally:
        c._track = track


def read_property(S, c, obj, prop):
    key, handle = obj['key'], obj['handle']
    if prop in ('visible', 'enabled', 'readonly'):
        fn = {'visible': S.tc_is_visible, 'enabled': S.tc_is_enabled, 'readonly': S.tc_is_readonly}[prop]
        result, slot = fn(key, handle), prop
    else:
        if obj.get('type') not in SCALAR_KINDS:
            raise Failure('unsupported_property', 'Use the document or specialized reading action for this field.')
        table = S._table_owner(key)
        if prop == 'text' and table:
            parent = S._ref_live_object(c, table)
            if not parent or not parent.get('handle'):
                raise Failure('ref_unavailable', 'The table is no longer available.')
            result, slot = S.tc_get_cell_text(table, obj['name'], parent['handle']), 'text'
        else:
            if table:
                parent = S._ref_live_object(c, table)
                if not parent or not parent.get('handle'):
                    raise Failure('ref_unavailable', 'The table is no longer available.')
                current = S.tc_get_current_item(table, parent['handle'])
                if [o.get('key') for o in current.get('item', [])] != [key] or not S._active_column_editor(c, key):
                    raise Failure('editor_unavailable', 'This column has no active editor. Request text to read its cell.')
            fn, slot = {'text': (S.tc_get_text, 'text'), 'presentation': (S.tc_get_data_presentation, 'presentation'),
                        'edit_text': (S.tc_get_edit_text, 'text')}[prop]
            result = fn(key, handle)
    if not result.get('ok') or result.get(slot) is None:
        raise Failure(result.get('code', 'value_unavailable'), result.get('error') or 'The requested property could not be read.')
    return result[slot]


def property_error(properties):
    if properties is None:
        return None
    if (not isinstance(properties, (list, tuple)) or not properties
            or any(type(p) is not str or p not in PROPERTIES for p in properties)
            or len(set(properties)) != len(properties)):
        return dict(ok=False, code='invalid_properties',
                    error='Supply unique property names: ' + ', '.join(PROPERTIES) + '.')
    return None


def _unavailable(item, prop, cause, *, keep=False):
    if not keep:
        item['values'][prop] = None
    item.setdefault('unavailable', {})[prop] = cause
    item['status'] = 'partial'


def _extra_fields(S, c, form_key, window, objects, results, properties):
    props = D.selected_properties(properties)
    batch = None
    failure = None
    try:
        service, schema = D.available(c)
        allowed = D.supported(props, schema)
        if allowed:
            pending = vars(c).get('_service_pending')
            if pending and not D.execution.owns_form_property_pending(c, service, pending):
                raise D.execution.Failure('execution_pending', 'Read the pending execution result before requesting form details.')
            # Internal structural observations must not evict previously issued refs.
            with D.budget(c) as expires, (S._refs.observation(c) if S._refs.observed(c) is None else nullcontext()):
                form, before = D.witness(S, c, form_key, window)
                native = {o['key']: o for o in before}
                eligible = [o for o in objects if D._same_element(o, native.get(o['key']))]
                batch = D.read_batch(S, c, form, eligible, before, allowed, schema, expires, selective=True)
                for obj in objects:
                    if not D._same_element(obj, native.get(obj['key'])):
                        batch.reject(obj['key'], 'context_unstable', 'The field changed before the property read.')
                if batch.values:
                    _, after = D.witness(S, c, form_key, window, expected=form)
                    D.confirm(S, batch, eligible, before, after)
        else:
            batch = D.Batch(schema)
    except (OSError, RuntimeError, ValueError, TypeError) as exc:
        batch = None
        failure = D.error_info(exc)

    for obj, item in zip(objects, results):
        key = obj['key']
        details = batch.values.get(key, {}) if batch is not None else {}
        for prop in props:
            if failure:
                _unavailable(item, prop, dict(failure))
            elif prop not in allowed:
                _unavailable(item, prop, dict(code='helper_version_mismatch',
                    error='The connected helper does not support this form property.'))
            elif prop not in details:
                _unavailable(item, prop, batch.refusal(key, prop))
            elif any(issue.get('property') in (None, prop) for issue in batch.issues.get(key, ())):
                _unavailable(item, prop, batch.refusal(key, prop))
            elif prop == 'choice_list' and ('choice_list_truncated' not in details or
                    any(issue.get('property') in (None, 'choice_list_truncated')
                        for issue in batch.issues.get(key, ())) or
                    details['choice_list_truncated'] and len(details[prop]) != 50):
                _unavailable(item, prop, dict(code='form_property_unavailable',
                    error='The choice-list coverage could not be confirmed.'))
            else:
                item['values'][prop] = details[prop]
                if prop == 'choice_list' and details['choice_list_truncated']:
                    _unavailable(item, prop, dict(code='choice_list_truncated',
                        error='Only the first 50 choice-list values were read.'), keep=True)
    return failure


def read_fields(S, entries, properties):
    c = S._need()
    out = {'ok': False, 'results': []}
    try:
        invalid = property_error(properties)
        if invalid:
            return dict(out, **{k: v for k, v in invalid.items() if k != 'ok'})
        props = NATIVE_PROPERTIES[:1] if properties is None else tuple(properties)
        native_props = tuple(p for p in props if p in NATIVE_PROPERTIES)
        extra_props = tuple(p for p in props if p in D.FIELD_PROPERTIES)
        with observations(c):
            objects, form = targets(S, c, entries)
            window = S._cell_window(c)
            if S._collection_parent(form) != window:
                raise Failure('form_not_active', 'Activate the owning form before reading its fields.')
            out['results'] = [dict(index=i, name=o.get('name'), status='not_read') for i, o in enumerate(objects)]
            for obj, item in zip(objects, out['results']):
                if native_props:
                    S._cell_window(c, window)
                    live(S, c, obj)
                item.update(status='read', values={})
                for prop in native_props:
                    try:
                        item['values'][prop] = read_property(S, c, obj, prop)
                    except (Failure, S.tc1c.OperationError) as exc:
                        item['values'][prop] = None
                        item.setdefault('unavailable', {})[prop] = error(exc)
                        item['status'] = 'partial'
                if native_props:
                    S._cell_window(c, window)
            if extra_props:
                failure = _extra_fields(S, c, form, window, objects, out['results'], extra_props)
                if failure:
                    out.update(failure)
                for item in out['results']:
                    item['values'] = {p: item['values'][p] for p in D.selected_properties(props) if p in item['values']}
        out['ok'] = all(r['status'] == 'read' for r in out['results'])
    except Exception as exc:
        out.update(error(exc))
        if 'extra_props' in locals() and extra_props:
            for item in out['results']:
                if item['status'] != 'not_read':
                    for prop in D.selected_properties(props):
                        if prop not in item['values']:
                            _unavailable(item, prop, error(exc))
    return out


def form_closed(S, c, form_key):
    """Only successful enumeration can establish closure; an inactive form is still open."""
    if not form_key or not S._guid_available(c, S.G.GET_CHILD_OBJECTS):
        return False
    window = S._collection_parent(form_key)
    if STRICT_PENDING.get():
        roots = strict_children(S, c, None)
        if not any(o.get('key') == window for o in roots):
            return True
        return not any(o.get('key') == form_key for o in strict_children(S, c, window))
    roots = S._read_children(c, None)
    if not roots.get('ok'):
        return False
    if not any(o.get('key') == window for o in S._coll(roots, remember=False)):
        return True
    forms = S._read_children(c, window)
    return bool(forms.get('ok') and not any(
        o.get('key') == form_key for o in S._coll(forms, window, remember=False)))


def ensure_area_pending(S, c, active_form):
    """Forget edits only when their form is confirmed closed, without changing focus."""
    closed = {}
    for key in tuple(getattr(c, '_pending_area_edits', ())):
        form_key = owner(S, key)
        if form_key not in closed:
            try:
                closed[form_key] = form_key != active_form and form_closed(S, c, form_key)
            except Exception:
                closed[form_key] = False
        if closed[form_key]:
            S._clear_pending_area_edit(c, key)
    if getattr(c, '_pending_area_edits', None):
        raise Failure('input_pending', 'Finish or cancel the existing document edit before reading table rows.')


def ensure_pending(S, c, allowed):
    pending = getattr(c, '_pending_text_input', None)
    if pending and pending != allowed:
        failure = S._check_pending_text_input(c)
        if failure:
            raise Failure(failure['code'], failure['error'], details=failure)
        if not getattr(c, '_pending_text_input', None):
            return
        # A user can resolve the dialog raised by input and explicitly move on.
        # The remembered input alone must not keep blocking the same form forever.
        form_key = owner(S, pending)
        active_window = S._cell_window(c)
        form = None
        if form_key and active_window == S._collection_parent(form_key):
            form = S._ref_live_object(c, form_key)
            current = S._input_current(c, form) if form else None
            # '' confirms no current element; None means the read was inconclusive.
            if current is not None and current != pending:
                clear_pending(c)
                return
        # Absence from a successfully read collection establishes closure. A failed
        # lookup, another active window or a preview alone does not establish it.
        if form is None and form_closed(S, c, form_key):
            clear_pending(c)
            return
        raise Failure('input_pending', 'Finish or cancel the existing field input before filling other fields.')


def check_value(S, requested, text, presentation=None):
    if requested == text or requested == presentation:
        return True, 'exact'
    if S._numeric_equivalent(requested, text) or S._numeric_equivalent(requested, presentation):
        return None, 'numeric_equivalent'
    return False, 'unconfirmed'


def field_value(S, c, obj):
    try:
        actual = read_property(S, c, obj, 'text')
    except Failure as exc:
        if 'select' not in obj or exc.code not in ('unsupported_receiver', 'unsupported_element_type'):
            raise
        actual = read_property(S, c, obj, 'presentation')
    return actual, read_property(S, c, obj, 'presentation')


def finish_known_field(S, c, obj, other, window):
    """A form can cycle Tab back to the same field. Use another requested field
    only after the underlying value confirms the input; never accept a pending reference.
    """
    with observations(c):
        S._cell_window(c, window)
        actual, presentation = field_value(S, c, obj)
        verified, _ = check_value(S, obj['text'], presentation)
        if verified is False:
            return False
        live(S, c, other)
        S._cell_ready(c, other['key'], other['handle'])
    require_result(S.tc_activate(other['key'], other['handle']))
    with observations(c):
        S._cell_window(c, window)
        form = S._ref_live_object(c, owner(S, obj['key']))
        current = S._input_current(c, form) if form else None
        if not current or current == obj['key']:
            return False
        clear_pending(c)
        return True


def checked(S, item, obj, actual, presentation=None):
    if 'select' in obj:
        selected = item['selection']
        verified = (selected.get('verified') is True and actual == selected.get('value_after')
                    and presentation == selected.get('presentation'))
        item.update(value_after=actual, presentation=presentation, verified=verified,
                    verification='selected_value_unchanged')
        if not verified:
            raise Failure('value_not_confirmed', 'The field no longer has the accepted selection.', item['index'])
        return
    if 'checked' in obj:
        state = checkbox_state(actual)
        item.update(value_after=actual, checked_after=state, verified=state == obj['checked'], verification='exact')
        if state != obj['checked']:
            raise Failure('value_not_confirmed', 'The checkbox does not have the requested state.', item['index'])
        return
    verified, verification = check_value(S, obj['text'], actual, presentation)
    item.update(value_after=actual, verified=verified, verification=verification)
    if presentation is not None: item['presentation'] = presentation
    if verified is False:
        raise Failure('value_not_confirmed', 'The accepted value does not confirm the requested text.', item['index'])


CHECKED_STEP = 'testpilot:set_checked'  # Recording event only; never a protocol method.
ROW_CHECKBOXES_STEP = 'testpilot:row_checkboxes'


def checkbox_state(text):
    states = {'да': True, 'нет': False, 'yes': True, 'no': False}
    value = text.strip().casefold() if isinstance(text, str) else None
    if value not in states:
        raise Failure('checkbox_state_unavailable', 'The checkbox state could not be read as Yes/No. No state is assumed.',
                      details={'value': text})
    return states[value]


def apply_checked_state(S, c, obj, before_text, read_after, toggle, *, guarded=False, record_locator=None):
    """One desired-state primitive. The caller owns the receiver/row proof.

    No second toggle is attempted on an ambiguous result. The semantic event
    is also necessary when the desired state was already satisfied.
    """
    before = checkbox_state(before_text)
    track = getattr(c, '_track', None)
    mark = len(track) if track is not None else None
    if before != obj['checked']:
        require_result(toggle())
    with observations(c):
        actual = read_after()
        if checkbox_state(actual) != obj['checked']:
            raise Failure('value_not_confirmed', 'The checkbox did not keep the requested state.')
    if mark is not None:
        encoded = (b'1' if obj['checked'] else b'0') + (b'!' if guarded else b'')
        if guarded and record_locator is not None:
            encoded=b'guarded:'+json.dumps(dict(record_locator,checked=obj['checked']),
                                          ensure_ascii=False).encode('utf-8')
        track[mark:] = [(CHECKED_STEP, obj['key'], encoded, 'action')]
    return dict(ok=True, changed=before != obj['checked'], checked=obj['checked'], verified=True,
                value_before=before_text, value_after=actual)


def apply_checkbox(S, c, obj):
    """Set a known state and record that state, including an already satisfied request."""
    with observations(c):
        if S._kind_of(c, obj['key']) != 'CheckBoxField':
            raise Failure('unsupported_element_type', 'checked requires a checkbox field.')
        S._cell_ready(c, obj['key'], obj['handle'])
        table = S._table_owner(obj['key'])
        if table:
            parent = S._ref_live_object(c, table)
            current = S.tc_get_current_item(table, parent['handle']) if parent else {}
            if [o.get('key') for o in current.get('item', [])] != [obj['key']]:
                raise Failure('column_not_current', 'Activate the checkbox column before setting its state.')
        window = S._cell_window(c)
        before = read_property(S, c, obj, 'text')
    def after():
        S._cell_window(c, window)
        return read_property(S, c, obj, 'text')
    result = apply_checked_state(S, c, obj, before, after, lambda: S.tc_set_check(obj['key'], obj['handle']))
    return {'ok': True, 'changed': result['changed']}


def empty_cell(S, c, key, handle, obj, window, *, row_guard=None):
    """Verify conditional empty text with the existing guarded editor readback."""
    if row_guard is not None:
        row_guard.check()
    current = S.tc_get_current_item(key, handle)
    items = current.get('item', [])
    if not current.get('ok') or len(items) != 1:
        raise Failure('editor_unavailable', 'The current column could not be identified for verification.')
    previous = items[0]
    require_result(S.tc_activate(obj['key'], obj['handle']))
    if row_guard is not None:
        row_guard.check()
        value_empty = S._verify_empty_cell(c, key, handle, obj, window, row_guard=row_guard)
        row_guard.check()
    else:
        value_empty = S._verify_empty_cell(c, key, handle, obj, window)
    if previous['key'] != obj['key']:
        require_result(S.tc_activate(previous['key'], previous['handle']))
        if row_guard is not None:
            row_guard.check()
        after = S.tc_get_current_item(key, handle)
        if [o.get('key') for o in after.get('item', [])] != [previous['key']]:
            raise Failure('verification_cleanup_failed', 'The current column could not be restored after verification.')
    return value_empty


def require_result(result):
    if not result.get('ok'):
        details = {k: result[k] for k in ('status_code', 'suggested_action', 'message', 'readonly', 'failure_context') if k in result}
        raise Failure(result.get('code', 'input_refused'), result.get('error') or 'Input was refused.', details=details)


def begin_record(S, c, action):
    return S._native_composite_begin(c, action)


def finish_record(S, c, mark, action, out):
    if mark is None:
        return
    # Do not send recovery/recording requests after a transport failure.
    if out.get('code') == 'batch_interrupted' or getattr(c, '_pending', 0):
        S._state.setdefault('rec_native_errors', []).append(action)
        return
    try:
        end = len(c._track)
        lost = S._synth_unhandled(c._track[mark:end])
        S._native_composite_end(c, mark, action)
        S._state.setdefault('rec_native_covered', []).append((mark, end))
        if lost:
            S._state.setdefault('rec_native_errors', []).extend(lost)
            out.update(ok=False, recording_complete=False, code='recording_incomplete',
                       error='Some actions could not be recorded. Inspect lost_actions when finishing the recording.')
    except Exception as exc:
        out.update(ok=False, recording_complete=False, **error(exc))


def row_objects(S, c, key, cells, columns=None, verify_live=True):
    values = bounded(cells, ['column', 'text'], allow_select=True)
    cols = S._table_columns(c, key) if columns is None else columns
    objects, seen = [], set()
    for i, value in enumerate(values):
        if value['column'] in seen:
            raise Failure('duplicate_column', 'Each column may appear only once.', i)
        seen.add(value['column'])
        found = [o for o in cols if o.get('name') == value['column']]
        expected_kind = 'CheckBoxField' if 'checked' in value else 'InputField'
        if len(found) != 1:
            detail = {'column': value['column']}
            suggestions = [o['name'] for o in cols if o.get('title') == value['column'] and o.get('name')]
            if suggestions:
                detail['suggested_columns'] = suggestions
            raise Failure('invalid_column', 'Use a unique column element name returned for this table.', i,
                          details=detail)
        if found[0].get('type') != expected_kind:
            raise Failure('invalid_column', 'Use text or select for input columns and checked for checkbox columns.', i,
                          details={'column': value['column'], 'type': found[0].get('type'),
                                   'expected_type': expected_kind})
        obj = {**found[0], **{k: value[k] for k in ('text', 'checked', 'select') if k in value}}
        if verify_live:
            live(S, c, obj)
        objects.append(obj)
    return objects


def add_rows(S, key, handle, rows):
    c = S._need()
    out = dict(ok=False, target=key, results=[], completed=0, added=0)
    current = None
    try:
        if not isinstance(rows, list) or not 1 <= len(rows) <= LIMIT:
            raise Failure('invalid_batch', 'Provide 1–100 rows, each with cells.')
        rows = [plain(r) for r in rows]
        if any(not isinstance(r, dict) or set(r) != {'cells'} for r in rows):
            raise Failure('invalid_batch', 'Each row must contain only cells.')
        values = []
        for i, row in enumerate(rows):
            try:
                values.append(bounded(row['cells'], ['column', 'text']))
            except Failure as exc:
                exc.details['row_index'] = i
                raise
        if sum(map(len, values)) > 1000:
            raise Failure('invalid_batch', 'At most 1000 cells may be filled in one call.')
        with observations(c):
            if S._key_class(key) != 'Table':
                raise Failure('invalid_table', 'Address a table.')
            live(S, c, dict(key=key, handle=handle))
            # Validate every row before the first mutation, including later bad columns.
            columns = S._table_columns(c, key)
            requested = {}
            for i, cells in enumerate(values):
                try:
                    requested.update((o['key'], o) for o in row_objects(S, c, key, cells, columns, False))
                except Failure as exc:
                    exc.details['row_index'] = i
                    raise
            for obj in requested.values():
                live(S, c, obj)
            ensure_pending(S, c, None)
            window = S._cell_window(c)
            form = owner(S, key)
            if not form or S._collection_parent(form) != window:
                raise Failure('form_not_active', 'Activate the owning form before adding rows.')
        out['results'] = [dict(index=i, status='not_executed', added=False) for i in range(len(rows))]
        for cells, current in zip(values, out['results']):
            with observations(c):
                S._cell_window(c, window)
                live(S, c, dict(key=key, handle=handle))
                S._cell_ready(c, key, handle)
                # Never implicitly finish a row the caller was already editing.
                mode = S._cell_flag(c, S.G.CURRENT_MODE_IS_EDIT, key, handle)
                if mode is not False:
                    raise Failure('row_edit_pending' if mode is True else 'edit_state_unavailable',
                                  'Finish or cancel the current row edit before adding rows.')
                try:
                    row_objects(S, c, key, cells, columns)
                except Failure as exc:
                    if exc.code not in ('ref_unavailable', 'invalid_column'):
                        raise
                    # Finishing the previous row may rebuild its columns too.
                    columns = S._table_columns(c, key)
                    row_objects(S, c, key, cells, columns)
            current.update(status='adding', added=None)
            require_result(S.tc_table_add_row(key, handle))
            with observations(c):
                S._cell_window(c, window)
                if S._cell_flag(c, S.G.CURRENT_MODE_IS_EDIT, key, handle) is not True:
                    raise Failure('row_add_unconfirmed',
                                  'Adding did not leave a new row in editing. Inspect the table before retrying.')
            current.update(status='filling', added=True)
            out['added'] += 1
            # Each fill owns its native recording fragment; AddRow is recorded normally.
            # Refresh after AddRow, which can rebuild dynamic columns. Reuse only for
            # this nested call, retaining its public recording/diagnostic wrappers.
            with observations(c):
                columns = S._table_columns(c, key)
            token = _ROW_COLUMNS.set((c, key, columns))
            try:
                result = S.tc_set_row_values(key, handle, cells)
            finally:
                _ROW_COLUMNS.reset(token)
            current['fill'] = result
            require_result(result)
            current['status'] = 'completed'
            out['completed'] += 1
        out['ok'] = True
    except Exception as exc:
        detail = error(exc)
        if 'index' in detail:
            detail['cell_index'] = detail.pop('index')
        out.update(detail)
        if current is not None:
            current.update(status='stopped', **detail)
            out['stopped_at'] = current['index']
    return out


def current_column_mode(S, c, key, handle, column, window, out):
    out['edit_finished'] = None
    S._cell_window(c, window)
    selected = S.tc_get_current_item(key, handle)
    require_result(selected)
    mode = S._cell_flag(c, S.G.CURRENT_MODE_IS_EDIT, key, handle)
    out['edit_finished'] = None if mode is None else not mode
    if [o.get('key') for o in selected.get('item', [])] != [column]:
        raise Failure('column_not_current', 'The form focused another column. Inspect the current editor.')
    if mode is None:
        raise Failure('edit_state_unavailable', 'The row edit mode could not be read.')
    return mode


def row_identity(S, c, key):
    state = S._table_reading.helper_state(S, c, key, row_identity=True)
    return state.get('row_identity') if state else None


def check_row_identity(S, c, key, original):
    if original is not None and row_identity(S, c, key) != original:
        raise Failure('current_row_changed', 'The original table row is no longer current. Inspect the table before continuing.')


def write(S, entries=None, key=None, handle=None, cells=None):
    c = S._need()
    row = key is not None
    action = 'set_row_values' if row else 'set_fields'
    out = {'ok': False, 'results': [], 'completed': 0, 'final_verified': None}
    if row:
        out['target'] = key
        out['edit_finished'] = None
    mark, current, window = None, None, None
    record_token = None
    direct_checks = False
    checkbox_row = False
    original_row = None
    track = batch_mark = None
    try:
        with observations(c):
            if row:
                if S._key_class(key) != 'Table':
                    raise Failure('invalid_table', 'Address a table.')
                live(S, c, {'key': key, 'handle': handle})
                cached = _ROW_COLUMNS.get()
                columns = cached[2] if cached and cached[0] is c and cached[1] == key else None
                objects = row_objects(S, c, key, cells, columns)
                form = owner(S, key)
                ensure_pending(S, c, None)
            else:
                objects, form = targets(S, c, entries, writing=True)
                ensure_pending(S, c, objects[0]['key'])
            window = S._cell_window(c)
            if not form or S._collection_parent(form) != window:
                raise Failure('form_not_active', 'Activate the owning form before filling it.')
            out['results'] = [dict(index=i, name=o.get('name'), status='not_executed') for i, o in enumerate(objects)]
            if row:
                S._cell_ready(c, key, handle)
                mode = S._cell_flag(c, S.G.CURRENT_MODE_IS_EDIT, key, handle)
                if mode is None:
                    raise Failure('edit_state_unavailable', 'The row edit mode could not be read.')
                out['edit_finished'] = not mode
                initially_editing = mode
                checkbox_row = all('checked' in obj for obj in objects)
        if not row:
            from _action_observation import prepare
            prepare(c, action)
        mark = begin_record(S, c, action)
        if mark is not None:
            record_token = _NATIVE_RECORD_OWNER.set(c)
        track = getattr(c, '_track', None) if checkbox_row else None
        batch_mark = len(track) if track is not None else None
        if checkbox_row:
            original_row = row_identity(S, c, key)
            direct_checks = original_row is not None and not initially_editing
        for obj, current in zip(objects, out['results']):
            current['status'] = 'checking'
            with observations(c):
                S._cell_window(c, window)
                live(S, c, obj)
                S._cell_ready(c, obj['key'], obj['handle'])
                if row:
                    before = S._obs_cell(c, key, handle, obj['name'])
                    if before is None:
                        raise Failure('value_unavailable', 'The current cell could not be read.')
                else:
                    before, _ = field_value(S, c, obj)
                current['value_before'] = before
                if 'checked' in obj:
                    current['checked_before'] = checkbox_state(before)
            if row:
                out['edit_finished'] = None
                require_result(S.tc_activate(obj['key'], obj['handle']))
                mode = current_column_mode(S, c, key, handle, obj['key'], window, out)
                check_row_identity(S, c, key, original_row)
                if not mode and current['index'] == 0 and not initially_editing and not direct_checks:
                    out['edit_finished'] = None
                    start = S.tc_change_row(key, handle)
                    if start.get('code') == 'row_edit_refused' and start.get('edit_mode') is False:
                        out['edit_finished'] = True
                    require_result(start)
                    mode = current_column_mode(S, c, key, handle, obj['key'], window, out)
                if mode:
                    direct_checks = False
                elif not direct_checks:
                    raise Failure('row_edit_interrupted', 'Row editing did not start or was interrupted. Inspect the table.')
            current['status'] = 'attempted'
            if 'select' in obj:
                result = S.tc_select_value(obj['key'], obj['handle'], **obj['select'])
                current['selection'] = result
            else:
                if direct_checks:
                    out['edit_finished'] = None  # The toggle may open an editor even if readback fails.
                result = (apply_checkbox(S, c, obj) if 'checked' in obj else
                          S.tc_input_text(obj['key'], obj['text'], obj['handle']))
            require_result(result)
            if not row and obj.get('text') and result.get('edit_finished') is False and len(objects) > 1:
                index = current['index']
                other = objects[index + 1] if index + 1 < len(objects) else objects[index - 1]
                if finish_known_field(S, c, obj, other, window):
                    result['edit_finished'] = True
            with observations(c):
                if row:
                    mode = current_column_mode(S, c, key, handle, obj['key'], window, out)
                    check_row_identity(S, c, key, original_row)
                    if mode:
                        direct_checks = False
                    elif not direct_checks:
                        raise Failure('row_edit_interrupted', 'The editor closed while filling the row. Inspect the table.')
                    actual = read_property(S, c, obj, 'text' if 'checked' in obj else 'edit_text')
                    checked(S, current, obj, actual)
                else:
                    S._cell_window(c, window)
                    if obj.get('text') and result.get('edit_finished') is not True:
                        raise Failure('input_pending', 'Input is unfinished or unverified. Inspect the field and any selection dialog.')
                    actual, presentation = field_value(S, c, obj)
                    checked(S, current, obj, actual, presentation)
            current['status'] = 'entered' if row and not direct_checks else 'completed'
            out['completed'] += 1
        current = None
        if row:
            out['edit_finished'] = None
            if direct_checks:
                with observations(c):
                    mode = current_column_mode(S, c, key, handle, objects[-1]['key'], window, out)
            if not direct_checks or mode:
                out['edit_finished'] = None
                require_result(S.tc_end_edit_row(key, handle))
            with observations(c):
                S._cell_window(c, window)
                mode = S._cell_flag(c, S.G.CURRENT_MODE_IS_EDIT, key, handle)
                out['edit_finished'] = None if mode is None else not mode
                if mode is not False:
                    raise Failure('row_edit_pending', 'The row still requires validation or value selection. Finish or cancel it explicitly.')
        with observations(c):
            out['final_verified'] = True
            for obj, item in zip(objects, out['results']):
                S._cell_window(c, window)
                live(S, c, obj)
                actual, presentation = ((S._obs_cell(c, key, handle, obj['name']), None) if row else field_value(S, c, obj))
                try:
                    if row and obj.get('text') == '' and actual not in ('', None) and empty_cell(S, c, key, handle, obj, window):
                        item.update(value_after=actual, verified=True, verification='empty_value')
                    else:
                        checked(S, item, obj, actual, presentation)
                    item['status'] = 'completed'
                    if item['verified'] is None and out['final_verified'] is True: out['final_verified'] = None
                    if not row and item['verified'] is True:
                        from _action_observation import written_value
                        written_value(c, 'set_fields', obj, text=actual, presentation=presentation)
                except Failure as exc:
                    if exc.code != 'value_not_confirmed':
                        raise
                    item['status'] = 'not_confirmed'
                    out['final_verified'] = False
            S._cell_window(c, window)
            if row:
                check_row_identity(S, c, key, original_row)
        out['ok'] = out['final_verified'] is not False
        if out['ok'] and track is not None:
            values = [{'column': obj['name'], 'checked': obj['checked']} for obj in objects]
            payload = json.dumps(values, ensure_ascii=False).encode('utf-8')
            track[batch_mark:] = [(ROW_CHECKBOXES_STEP, key, payload, 'action')]
        if not out['ok']:
            out.update(code='final_values_not_confirmed', error='Some values changed or could not be confirmed after filling. Inspect results before continuing.')
    except Exception as exc:
        detail = error(exc)
        if row and detail.get('status_code') == 11:
            with observations(c):
                detail = S._table_edit_diagnostic(c, key, detail)
        if row and detail.get('code') == 'verification_cleanup_failed':
            out['edit_finished'] = None
        out.update(detail)
        if current is not None:
            current.update(status='stopped', **detail)
            out['stopped_at'] = current['index']
        out['ok'] = False
        out['final_verified'] = None
    finally:
        try:
            if not out['ok'] and track is not None and len(track) > batch_mark:
                # Even a refused change can move the cursor in a form handler.
                S._state.setdefault('rec_native_errors', []).append(action)
                out['recording_complete'] = False
            finish_record(S, c, mark, action, out)
        finally:
            if record_token is not None:
                _NATIVE_RECORD_OWNER.reset(record_token)
    return out
