"""Batched, read-only properties of an already open managed form."""
from collections import Counter
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
import math
import re
import time

import _code_execution as execution


CAPABILITY = 'form_details_projection'
NONE, LEGACY, PROJECTED = 'none', 'legacy', 'projection_v1'
LEGACY_FIELDS = ('text_edit', 'input_hint', 'type_restriction', 'choice_mode',
                 'choice_parameters', 'choice_links', 'choice_list', 'choice_list_truncated')
NEW_FIELDS = ('mask', 'format', 'edit_format', 'min_value', 'max_value', 'multiline', 'unfilled_mark')
FIELD_PROPERTIES = LEGACY_FIELDS + NEW_FIELDS
TABLE_PROPERTIES = ('selection_mode', 'has_current_row')
CONTEXT_PROPERTIES = FIELD_PROPERTIES + TABLE_PROPERTIES
_NATIVE_KINDS = {'InputField': 'input', 'CheckBoxField': 'checkbox', 'LabelField': 'label',
                 'TrackBarField': 'track_bar', 'ProgressBarField': 'progress_bar'}
_APPLICABLE = {'input': frozenset(FIELD_PROPERTIES),
               'checkbox': frozenset(('type_restriction', 'edit_format')),
               'label': frozenset(('type_restriction', 'format')),
               'track_bar': frozenset(('type_restriction', 'min_value', 'max_value')),
               'progress_bar': frozenset(('type_restriction', 'min_value', 'max_value')),
               'other_field': frozenset(('type_restriction',)),
               'table': frozenset(TABLE_PROPERTIES), 'other': frozenset()}
_STRINGS = frozenset(('type', 'control_type', 'input_hint', 'mask', 'format', 'edit_format'))
_BOOLS = frozenset(('text_edit', 'choice_mode', 'choice_list_truncated', 'has_current_row', 'unfilled_mark'))
_NUMBER = re.compile(r'-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?\Z')
_suppressed = ContextVar('form_details_suppressed', default=False)


@contextmanager
def suppress():
    token = _suppressed.set(True)
    try:
        yield
    finally:
        _suppressed.reset(token)


def disabled():
    return execution.SETTINGS.form_details == 'false' or _suppressed.get()


def available(client, schema=None):
    if disabled() or schema == NONE:
        raise execution.Failure('form_details_unavailable', 'Additional form properties are disabled.')
    service = vars(client).get('_testpilot_service')
    if not service:
        raise execution.Failure('helper_not_ready', 'Launch the client with Testpilot.epf to read form details.')
    capabilities = service.get('capabilities', ())
    if 'form_details' not in capabilities or schema == PROJECTED and CAPABILITY not in capabilities:
        raise execution.Failure('helper_version_mismatch', 'The connected helper does not support the requested form properties.')
    return service, schema or (PROJECTED if CAPABILITY in capabilities else LEGACY)


def available_schema(client):
    try:
        return available(client)[1]
    except execution.Failure:
        return NONE


def saved_schema(capture):
    """Interpret both current and older saved observations without live I/O."""
    meta = capture.get('history_metadata', capture)
    spec = meta.get('spec') or {}
    schema = spec.get('details_schema', meta.get('details_schema'))
    if schema in (NONE, LEGACY, PROJECTED):
        return schema
    elements = capture.get('elements', ())
    rows = list(elements.values()) if isinstance(elements, dict) else elements
    status = capture.get('form_details', capture.get('context', {}).get('form_details', {}))
    if (status.get('code') in ('helper_not_ready', 'helper_version_mismatch', 'form_details_unavailable')
            and not any(isinstance(o.get('details'), dict) for o in rows)):
        return NONE
    if spec:
        return LEGACY if 'details' in spec.get('captured_properties', ()) else NONE
    return LEGACY if 'form_details' in capture and (
        any('details' in o for o in rows) or status.get('complete') is True) else NONE


def signature_for_saved(capture, signature):
    schema = saved_schema(capture)
    if 'observation' in signature:
        return dict(signature, observation={'details_schema': schema, **signature['observation']})
    return {'details_schema': schema, **signature}


def selected_properties(properties):
    props = tuple(properties)
    return props + ('choice_list_truncated',) if 'choice_list' in props and 'choice_list_truncated' not in props else props


def supported(properties, schema):
    allowed = CONTEXT_PROPERTIES if schema == PROJECTED else LEGACY_FIELDS + TABLE_PROPERTIES
    return tuple(p for p in selected_properties(properties) if p in allowed)


@contextmanager
def budget(client):
    old = getattr(client, '_io_deadline', None)
    now = time.monotonic()
    expires = min(now + 30, old if old is not None else float('inf'))
    max_action = vars(client).get('_max_action_time')
    if max_action and max_action > 0:
        expires = min(expires, now + max_action)
    if expires <= now:
        raise _failure('execution_timeout', 'No time remains to read form details.')
    client._io_deadline = expires
    try:
        yield expires
    finally:
        client._io_deadline = old


def remaining(expires):
    timeout = expires - time.monotonic()
    if timeout <= 0:
        raise execution.Failure('execution_timeout', 'No time remains to read form details.')
    return timeout


def _failure(code='helper_protocol_error', message='Invalid element details response.'):
    return execution.Failure(code, message)


def error_info(exc):
    if isinstance(exc, execution.Failure):
        return {k: v for k, v in exc.result.items() if k != 'ok'}
    if hasattr(exc, 'code'):
        return dict(code=exc.code, error=str(exc))
    if isinstance(getattr(exc, 'details', None), dict):
        return dict(code=exc.details.get('code', 'form_details_failed'), error=str(exc))
    if isinstance(exc, TimeoutError):
        return dict(code='execution_timeout', error=str(exc) or 'The form-property read timed out.')
    return dict(code='form_details_failed', error=str(exc))


def native_kind(obj):
    if obj.get('class') == 'EditField':
        return _NATIVE_KINDS.get(obj.get('type'), 'other_field')
    return 'table' if obj.get('class') == 'Table' else 'other'


def _numeric_boundary(value):
    if value is None:
        return None
    token = value.get('number_text') if isinstance(value, dict) and set(value) == {'number_text'} else None
    try:
        if not isinstance(token, str) or len(token) > 128 or not _NUMBER.fullmatch(token):
            raise ValueError
        number = Decimal(token)
        if not number.is_finite():
            raise ValueError
        _, digits, exponent = number.as_tuple()
        # Reject large exponents before any integer conversion/decimal expansion.
        if abs(exponent) > 128 or len(digits) > 128:
            raise ValueError
        if number == 0:
            return 0
        count = len(digits)
        while count > 1 and digits[count-1] == 0:
            count -= 1
            exponent += 1
        whole = max(0, count + exponent)
        fraction = max(0, -exponent)
        if count > 38 or whole + fraction > 38:
            raise ValueError
        if exponent >= 0:
            return int(number)
        result = float(number)
        if not math.isfinite(result) or Decimal(str(result)) != number:
            raise ValueError
        return result
    except (ValueError, InvalidOperation, OverflowError):
        raise _failure('numeric_value_unavailable', 'The numeric boundary cannot be represented exactly.') from None


def _value(prop, value, projected):
    if prop in _STRINGS and not isinstance(value, str) or prop in _BOOLS and type(value) is not bool:
        raise _failure()
    if prop == 'multiline' and value is not None and type(value) is not bool:
        raise _failure()
    if prop in ('min_value', 'max_value') and projected:
        return _numeric_boundary(value)
    if prop == 'selection_mode' and value not in ('single', 'multiple'):
        raise _failure()
    if prop in ('type_restriction', 'choice_parameters', 'choice_links', 'choice_list') and not isinstance(value, list):
        raise _failure()
    if prop == 'type_restriction' and projected:
        if any(not isinstance(t, dict) or not isinstance(t.get('type'), str)
               or not isinstance(t.get('metadata'), str) or not isinstance(t.get('qualifiers'), dict)
               for t in value):
            raise _failure(message='Invalid form type restrictions.')
    if prop == 'choice_parameters':
        if any(not isinstance(p, dict) or not isinstance(p.get('name'), str) or 'value' not in p for p in value):
            raise _failure(message='Invalid form choice parameters.')
        return [dict(name=p['name'], value=p['value']) for p in value]
    if prop == 'choice_links' and projected:
        if any(not isinstance(p, dict) or not isinstance(p.get('name'), str)
               or not isinstance(p.get('data_path'), str) for p in value):
            raise _failure(message='Invalid form choice links.')
    if prop == 'choice_list':
        if len(value) > 50 or any(not isinstance(c, dict) or 'value' not in c
                                  or not isinstance(c.get('presentation'), str) for c in value):
            raise _failure(message='Invalid form choice list.')
        return [dict(presentation=c['presentation'], value=c['value']) for c in value]
    return value


def _valid_name(name):
    return isinstance(name, str) and bool(name.strip())


def _name_counts(structure):
    return Counter(o['name'] for o in {o['key']: o for o in structure}.values() if _valid_name(o.get('name')))


def _same_element(a, b):
    return bool(b and a.get('handle') and b.get('handle') and a['handle'].lower() == b['handle'].lower()
                and all(a.get(k) == b.get(k) for k in ('key', 'name', 'class', 'type')))


@dataclass
class Batch:
    schema: str
    values: dict = field(default_factory=dict)
    issues: dict = field(default_factory=dict)
    kinds: dict = field(default_factory=dict)

    def issue(self, key, code, message, prop=None):
        self.issues.setdefault(key, []).append(dict(code=code, error=message,
            **({'property': prop} if prop is not None else {})))

    def reject(self, key, code, message):
        self.values.pop(key, None)
        self.kinds.pop(key, None)
        self.issues.pop(key, None)
        self.issue(key, code, message)

    def refusal(self, key, prop):
        for issue in self.issues.get(key, ()):
            if issue.get('property') in (None, prop):
                return {'code': 'form_property_unavailable', **{k: v for k, v in issue.items() if k != 'property'}}
        not_applicable = key in self.kinds and prop not in _APPLICABLE[self.kinds[key]]
        return dict(code='unsupported_property' if not_applicable else 'form_property_unavailable',
                    error='The requested property is not available for this element.')


def _request(runtime, client, service, form_id, names, props, schema, expires):
    pending = vars(client).get('_service_pending')
    if pending and not execution.owns_form_property_pending(client, service, pending):
        raise _failure('execution_pending', 'Read the pending execution result before requesting form details.')
    options = dict(form_id=form_id, items=names)
    if schema == PROJECTED:
        options['properties'] = list(props)
    for attempt in range(2):
        response = execution.execute(runtime, client, mode='form_details', context='client',
            options=options, timeout=remaining(expires), check_permissions=False,
            purpose=execution.FORM_PROPERTY_READ)
        if response.get('code') != 'previous_execution_completed':
            break
        # Recovery never supplies data to this observation.
        if not pending or attempt:
            break
    if not response.get('ok'):
        raise execution.Failure(response.get('code', 'form_details_failed'),
            response.get('error') or 'The form properties could not be read.',
            **{k: v for k, v in response.items() if k not in ('ok', 'code', 'error')})
    return response.get('result')


def read_batch(runtime, client, form, objects, structure, properties, schema, expires, *, selective=False):
    service, schema = available(client, schema)
    if (not isinstance(properties, (list, tuple)) or
            any(type(p) is not str or p not in CONTEXT_PROPERTIES for p in properties)
            or len(set(properties)) != len(properties)):
        raise _failure('invalid_form_properties', 'Supply unique supported form-property names.')
    props = supported(properties, schema)
    batch = Batch(schema)
    counts = _name_counts(structure)
    targets = {}
    for obj in objects:
        name = obj.get('name')
        if not _valid_name(name) or counts[name] != 1:
            batch.issue(obj['key'], 'form_properties_unavailable',
                        'The element has no unambiguous name in the open form.')
        else:
            targets[name] = obj
    if not targets or not props:
        return batch
    if len(targets) > 10000:
        raise _failure('invalid_form_properties', 'The form exceeds 10000 elements.')
    form_id = form['key'].rsplit('.ManagedForm[', 1)[-1].removesuffix(']')
    data = _request(runtime, client, service, form_id, list(targets), props, schema, expires)
    if not isinstance(data, dict) or data.get('form_id') != form_id:
        raise _failure(message='The helper returned properties of a different form.')
    if data.get('found') is False:
        raise _failure('context_unstable', 'The described form is no longer open.')
    projected = schema == PROJECTED
    if (data.get('found') is not True or not isinstance(data.get('items'), list)
            or projected and (data.get('schema') != PROJECTED or data.get('properties') != list(props))):
        raise _failure(message='Invalid form details response or projection.')
    seen = set()
    for item in data['items']:
        if (not isinstance(item, dict) or not isinstance(item.get('name'), str)
                or item['name'] not in targets or item['name'] in seen or not isinstance(item.get('type'), str)
                or not isinstance(item.get('errors', []), list)
                or any(not isinstance(e, dict) or not isinstance(e.get('property'), str)
                       or not isinstance(e.get('error'), str) or 'code' in e and not isinstance(e['code'], str)
                       for e in item.get('errors', []))):
            raise _failure()
        name = item['name']
        seen.add(name)
        obj = targets[name]
        key = obj['key']
        if not projected:
            # Keep the established wide-response contract for old helpers.
            if item.get('errors'):
                batch.issues[key] = item['errors']
            if selective:
                # An old helper reads more than requested. A malformed value
                # outside the projection is not evidence against a selected one.
                values = {}
                for prop in props:
                    if prop in item:
                        try:
                            values[prop] = _value(prop, item[prop], False)
                        except execution.Failure as exc:
                            batch.issue(key, exc.result['code'], str(exc), prop)
                batch.values[key] = values
            else:
                batch.values[key] = {k: _value(k, v, False) for k, v in item.items() if k not in ('name', 'errors')}
            continue
        kind = item.get('kind')
        if not isinstance(kind, str) or kind not in _APPLICABLE or kind != native_kind(obj):
            batch.issue(key, 'form_properties_unavailable', 'The helper element type does not match the observed field.')
            continue
        batch.kinds[key] = kind
        expected = _APPLICABLE[kind].intersection(props)
        extras = item.keys() - {'name', 'type', 'control_type', 'kind', 'errors'} - expected
        if extras or ('control_type' in item and not isinstance(item['control_type'], str)):
            raise _failure()
        errors = {}
        for issue in item.get('errors', []):
            prop = issue['property']
            if prop not in expected or prop in errors:
                raise _failure()
            errors[prop] = issue
        values = {k: item[k] for k in ('type', 'control_type') if k in item}
        for prop in props:
            if prop not in expected:
                continue
            if (prop in item) == (prop in errors):
                batch.issue(key, 'helper_protocol_error', 'The requested property has no unique confirmed result.', prop)
            elif prop in errors:
                batch.issue(key, errors[prop].get('code', 'form_property_unavailable'), errors[prop]['error'], prop)
            else:
                try:
                    values[prop] = _value(prop, item[prop], True)
                except execution.Failure as exc:
                    batch.issue(key, exc.result['code'], str(exc), prop)
        if 'choice_list' in values and ('choice_list_truncated' not in values or
                values['choice_list_truncated'] and len(values['choice_list']) != 50):
            values.pop('choice_list')
            batch.issue(key, 'helper_protocol_error', 'The choice-list coverage could not be confirmed.', 'choice_list')
        batch.values[key] = values
    for name, obj in targets.items():
        if name not in seen:
            batch.issue(obj['key'], 'form_properties_unavailable',
                        "No matching element in the form's element collection.")
    return batch


def witness(runtime, client, form_key, window, *, expected=None):
    """Read one common native witness. No publication of internal references."""
    try:
        runtime._cell_window(client, window)
        form = runtime._ref_live_object(client, form_key)
        if not form or not form.get('handle') or form.get('class') != 'ManagedForm' or form.get('key') != form_key or (
                expected is not None and (form['key'], form['handle']) != (expected['key'], expected['handle'])):
            raise _failure('context_unstable', 'The addressed form is no longer the same open form.')
        structure = runtime._search_objects(client, form_key, strict=True)
        runtime._cell_window(client, window)
        return dict(form), [dict(o) for o in structure]
    except execution.Failure:
        raise
    except (OSError, RuntimeError, ValueError, getattr(runtime, '_CellEditFailure', RuntimeError)) as exc:
        info = error_info(exc)
        raise execution.Failure(info['code'], info['error']) from exc


def confirm(runtime, batch, objects, before, after):
    original = {o['key']: o for o in before}
    by_key = {o['key']: o for o in after}
    counts = _name_counts(after)
    def same_ancestors(key):
        # A column's own address is insufficient if its containing table was
        # replaced. Use the already captured common structures on both sides.
        key = runtime._collection_parent(key)
        while key:
            if key in original or key in by_key:
                a, b = original.get(key), by_key.get(key)
                if (not a or not b or any(a.get(k) != b.get(k) for k in ('key', 'name', 'class', 'type'))
                        or (a.get('handle') or '').lower() != (b.get('handle') or '').lower()):
                    return False
            key = runtime._collection_parent(key)
        return True
    for obj in objects:
        if obj['key'] in batch.values and (not _same_element(obj, by_key.get(obj['key']))
                or counts[obj.get('name')] != 1 or not same_ancestors(obj['key'])):
            batch.reject(obj['key'], 'context_unstable', 'The field changed during the property read.')


def enrich(runtime, client, result, *, structure=None, schema=None, verify_after=False):
    mode = execution.SETTINGS.form_details
    if disabled() or schema == NONE:
        return NONE
    service = vars(client).get('_testpilot_service')
    if not service and mode == 'auto' and schema is None:
        return NONE
    status = result['form_details'] = dict(complete=False)
    actual = NONE
    try:
        _, actual = available(client, schema)
        form = result['form']
        objects = [o for o in result['elements'] if o.get('name') and o['key'] != form['key']]
        with budget(client) as expires:
            batch = read_batch(runtime, client, form, objects,
                result['elements'] if structure is None else structure, CONTEXT_PROPERTIES, actual, expires)
            if verify_after and batch.values:
                with (runtime._refs.observation(client) if runtime._refs.observed(client) is None else nullcontext()):
                    _, after = witness(runtime, client, form['key'], runtime._collection_parent(form['key']), expected=form)
                confirm(runtime, batch, objects, result['elements'] if structure is None else structure, after)
        errors = [dict(name=o.get('name'), **issue) for o in objects for issue in batch.issues.get(o['key'], ())]
        for element in result['elements']:
            element['details'] = batch.values.get(element['key'])
        status.update(complete=not errors, errors=errors)
    except (OSError, RuntimeError, ValueError, TypeError) as exc:
        status.update(error_info(exc))
    return actual
