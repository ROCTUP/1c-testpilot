"""Selective, witnessed observations of managed forms.

The structural search is still the platform's flat native search. Only the
property/interaction reads and table preparation are scoped. Historical data
and public reference publication are deliberately separate from this module.
"""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Literal
import time

import _collection
import _form_details
import _protocol_stats
import _refs
import _snapshots as N
import _snapshot_delivery
import _snapshot_tables as tables
import tc1c
import guids as G


ReadProfile = Literal['structure', 'availability', 'interaction_state', 'field_values', 'full']
Property = Literal['visible', 'enabled', 'readonly', 'presentation', 'modified', 'pages', 'interaction', 'details']
Properties = list[Property]
Section = Literal['summary', 'elements', 'tables', 'table_rows', 'errors', 'interaction']
PROPERTY_ORDER = (*N.PROPERTIES, 'modified', 'pages', 'interaction', 'details')
PROFILES = {
    'structure': (),
    'availability': ('visible', 'enabled', 'pages'),
    'interaction_state': ('visible', 'enabled', 'readonly', 'modified', 'pages', 'interaction'),
    'field_values': (*N.PROPERTIES, 'modified', 'pages'),
    'full': PROPERTY_ORDER,
}
OFFLINE = frozenset(('read_snapshot', 'compare_snapshots'))
LIVE = frozenset(('get_context', 'create_snapshot'))
ELEMENT_PROPERTIES = (*N.PROPERTIES, 'details')
_ADDRESS = frozenset(('key', 'ref', 'root_key', 'root_ref'))
_LIVE_ARGS = _ADDRESS | {'read_profile', 'properties', 'include_tables', 'max_rows', 'visible_only', 'include_commands'}
_HISTORY_ARGS = {'snapshot_id', 'section', 'limit', 'offset'}
_USE_WITNESS = ContextVar('form_input_witness', default=None)
_STRUCTURE_EVIDENCE = ContextVar('form_structure_evidence', default=None)


def scoped(action, args):
    return (action in LIVE and (args.get('read_profile') is not None or args.get('properties') is not None
            or action == 'create_snapshot' and (args.get('root_key') is not None or args.get('root_ref') is not None
                or args.get('visible_only', False) is not False or args.get('include_commands', True) is not True)))


def requested(action, args):
    return (action in OFFLINE or scoped(action, args) or
            action == 'create_snapshot' and any(k in args and args[k] is not None
                                               for k in ('root_key', 'root_ref', 'visible_only', 'include_commands')))


def public_error(action, arguments):
    """Validate raw parameters before the merged MCP schema or live ref lookup."""
    if action == 'get_context' and (invalid := _protocol_stats.argument_error(action, arguments)):
        return invalid
    if not requested(action, arguments):
        return None
    args = {k: v for k, v in arguments.items() if v is not None and k not in ('action', 'connection_id', 'check')}

    def bad(message, code='invalid_argument'):
        return dict(ok=False, code=code, error=message)

    if action in LIVE:
        allowed = _LIVE_ARGS | ({'save_as_snapshot', 'result_mode', 'include_protocol_stats'}
                                if action == 'get_context' else set())
        if args.keys() - allowed:
            return bad('Pass only the parameters of this form action.')
        if ('key' in args and 'ref' in args) or ('root_key' in args and 'root_ref' in args):
            return bad('Use one address representation for each target.')
        if 'read_profile' in args and 'properties' in args:
            return bad('Choose read_profile or properties, not both.')
        profile = args.get('read_profile')
        if profile is not None and (type(profile) is not str or profile not in PROFILES):
            return bad('read_profile must be structure, availability, interaction_state, field_values or full.')
        for name in ('visible_only', 'include_commands', 'include_tables', 'save_as_snapshot'):
            if name in args and type(args[name]) is not bool:
                return bad(name + ' must be a boolean.')
        if 'max_rows' in args and (type(args['max_rows']) is not int or not 1 <= args['max_rows'] <= 10000):
            return bad('max_rows must be an integer from 1 to 10000.')
        if 'result_mode' in args and args['result_mode'] not in ('full', 'changes'):
            return bad('result_mode must be full or changes.')
        for name in _ADDRESS & args.keys():
            if type(args[name]) is not str or not args[name]:
                return bad(name + ' must be a nonempty address.')
    else:
        allowed = _HISTORY_ARGS | ({'node_id', 'depth', 'name', 'title', 'cls', 'type', 'properties'}
                                   if action == 'read_snapshot' else {'other_snapshot_id'})
        if args.keys() - allowed:
            return bad('Historical reads take snapshot IDs, not live UI addresses or other action parameters.')
        for name in ('snapshot_id', 'other_snapshot_id') if action == 'compare_snapshots' else ('snapshot_id',):
            if type(args.get(name)) is not str or not args[name] or len(args[name]) > 96:
                return bad(name + ' must be a saved snapshot ID.')
        section = args.get('section', 'elements')
        sections = ('summary', 'elements', 'tables', 'interaction') if action == 'compare_snapshots' else (
                    'summary', 'elements', 'tables', 'table_rows', 'errors', 'interaction')
        if type(section) is not str or section not in sections:
            return bad('The requested section is not supported by this action.')
        if 'limit' in args and (type(args['limit']) is not int or not 1 <= args['limit'] <= 1000):
            return bad('limit must be an integer from 1 to 1000.', 'invalid_limit')
        if 'offset' in args and (type(args['offset']) is not int or args['offset'] < 0):
            return bad('offset must be a nonnegative integer.', 'invalid_offset')
        if section == 'summary' and (args.get('limit', 100) != 100 or args.get('offset', 0) != 0):
            return bad('summary is not paginated.')
        if action == 'read_snapshot':
            fields = {'depth', 'name', 'title', 'cls', 'type', 'properties'}
            if section != 'elements' and fields & args.keys():
                return bad('Element filters and properties apply only to section=elements.')
            if section == 'table_rows' and 'node_id' not in args:
                return bad('table_rows requires the historical node_id of a table.')
            if 'node_id' in args and (section not in ('elements', 'table_rows') or
                    type(args['node_id']) is not str or not args['node_id'] or len(args['node_id']) > 96):
                return bad('node_id must identify an element or table in this snapshot.')
            if 'depth' in args and (type(args['depth']) is not int or args['depth'] < 0):
                return bad('depth must be a nonnegative integer.')
            if any(type(args[k]) is not str for k in ('name', 'title', 'cls', 'type') if k in args):
                return bad('Element filters must be strings.')
    if 'properties' in args:
        props = args['properties']
        allowed_props = PROPERTY_ORDER if action in LIVE else ELEMENT_PROPERTIES
        if (type(props) is not list or any(type(p) is not str or p not in allowed_props for p in props)
                or len(set(props)) != len(props)):
            return bad('properties must contain distinct supported names: ' + ', '.join(allowed_props))
    return None


@contextmanager
def input_witness():
    previous = _USE_WITNESS.get()
    values = dict(previous or {})
    token = _USE_WITNESS.set(values)
    try:
        yield values
    finally:
        _USE_WITNESS.reset(token)


def witness_address(key, handle):
    values = _USE_WITNESS.get()
    if values is not None and key and handle:
        values[key] = handle


def expected_handle(key):
    return (_USE_WITNESS.get() or {}).get(key)


def same_address(a, b):
    return (a.get('key') == b.get('key') and bool(a.get('handle')) and
            a.get('handle') == b.get('handle'))


def structure_signature(objects):
    return {o['key']: tuple(o.get(p) for p in ('handle', 'class', 'type', 'name', 'title')) for o in objects}


def decode_structure(raw, root, method=G.GET_CHILD_OBJECTS):
    """A complete native object list, before deduplication or reference publication."""
    if not isinstance(raw, (bytes, bytearray)):
        raise N.Failure('snapshot_structure_unavailable', 'The form structure reply is not a native frame.')
    pos = tc1c._reply_status_offset(raw, method, expected_receiver=root)
    end = tc1c.result_end(raw)
    if pos is None or end <= pos + 3 or raw[pos:pos+3] != b'\x81'*3:
        raise N.Failure('snapshot_structure_unavailable', 'The form structure reply could not be identified.')
    i = pos + 3
    tag = raw[i]
    i += 1
    if 0xe1 <= tag <= 0xea:
        count = tag - 0xe1
    elif tag in (0xeb, 0xed, 0xef):
        width = {0xeb: 1, 0xed: 2, 0xef: 4}[tag]
        if i + width > end:
            raise N.Failure('snapshot_structure_unavailable', 'The form structure count is incomplete.')
        count = int.from_bytes(raw[i:i+width], 'little')
        i += width
    else:
        raise N.Failure('snapshot_structure_unavailable', 'The form structure count could not be read.')
    try:
        spans = _collection.confirmed_records(raw, i, end, count)
        decoded = _collection.decode_collection(raw[:end], _spans=spans)
    except (ValueError, UnicodeError, IndexError) as exc:
        raise N.Failure('snapshot_structure_unavailable', 'The form structure reply is incomplete or unrecognized.') from exc
    unique = {}
    for obj in decoded:
        key = obj['key']
        if key in unique and obj != unique[key]:
            raise N.Failure('snapshot_unstable', 'Conflicting addresses were returned for one form element.')
        if not _collection.is_object_key(key) or (root and not key.startswith(root + '.')):
            raise N.Failure('snapshot_structure_unavailable', 'A form structure record is outside the search root.')
        unique[key] = obj
    return list(unique.values())


@contextmanager
def structure_evidence(root):
    evidence = []
    token = _STRUCTURE_EVIDENCE.set((root, evidence))
    try:
        yield evidence
    finally:
        _STRUCTURE_EVIDENCE.reset(token)


def record_structure(root, raw):
    trace = _STRUCTURE_EVIDENCE.get()
    if trace is not None and trace[0] == root:
        try:
            decode_structure(raw, root)
        except (N.Failure, ValueError, IndexError, TypeError):
            trace[1].append(False)
        else:
            trace[1].append(True)


@dataclass(frozen=True)
class Spec:
    profile: str
    properties: tuple
    root_key: str | None
    visible_only: bool
    include_commands: bool
    include_tables: bool
    max_rows: int
    details_schema: str | None = None
    details_baseline_error: str | None = None

    @classmethod
    def make(cls, read_profile, properties, root_key, visible_only, include_commands, include_tables, max_rows):
        profile = read_profile or ('custom' if properties is not None else 'full')
        chosen = properties if properties is not None else PROFILES[profile]
        return cls(profile, tuple(p for p in PROPERTY_ORDER if p in chosen), root_key,
                   visible_only, include_commands, include_tables, max_rows)

    @property
    def guarded(self):
        return self.include_tables or bool(set(self.properties) & {'presentation', 'modified', 'interaction'})

    def descriptor(self):
        return dict(version=1, profile=self.profile, properties=list(self.properties), scope='subtree' if self.root_key else 'form',
                    visible_only=self.visible_only, include_commands=self.include_commands,
                    include_tables=self.include_tables, max_rows=self.max_rows, sequential=True)

    def stored(self, root, details_policy, captured, details_schema):
        return dict(**self.descriptor(), root_key=self.root_key, root_handle=root.get('handle'),
                    details_policy=details_policy, captured_properties=list(captured), details_schema=details_schema)

    @classmethod
    def restore(cls, options, *, details_schema=None, details_baseline_error=None):
        return cls(options['profile'], tuple(options['properties']), options['root_key'], options['visible_only'],
                   options['include_commands'], options['include_tables'], options['max_rows'],
                   details_schema, details_baseline_error)


def form_and_window(S, c, key):
    window = S._window(c)
    if not window.get('key'):
        raise N.Failure('active_window_unavailable', 'The active form cannot be identified.')
    if key is None:
        candidates = [o for o in S._search_objects(c, window['key'], strict=True) if o.get('class') == 'ManagedForm']
        if len(candidates) != 1:
            raise N.Failure('form_required', 'Pass the ref of one ManagedForm.')
        key = candidates[0]['key']
    if S._key_class(key) != 'ManagedForm':
        raise N.Failure('unsupported_receiver', 'Pass a ManagedForm ref.')
    if S._collection_parent(key) != window['key']:
        raise N.Failure('inactive_form', 'Activate this form before reading its context.')
    form = S._ref_live_object(c, key)
    if form and form.get('handle'):
        N.observe_form(S, form)
    if not form or not form.get('handle') or (expected_handle(key) and form['handle'] != expected_handle(key)):
        raise N.Failure('snapshot_form_unavailable', 'The addressed form is no longer available.')
    _refs.remember_observed(c, [form], replace=True)
    return form, window['key']


class Observer:
    def __init__(self, S, c, form, spec, objects):
        self.S, self.c, self.form, self.spec = S, c, form, spec
        self.objects = {o['key']: o for o in objects}
        self.nodes = {**self.objects, form['key']: form}
        self.root_key = spec.root_key or form['key']
        self.root = self.nodes.get(self.root_key)
        if not self.root or (expected_handle(self.root_key) and self.root.get('handle') != expected_handle(self.root_key)):
            raise N.Failure('snapshot_root_unavailable', 'The root is not an available element of this form.')
        self.parents = {k: S._collection_parent(k) for k in self.objects}
        self.depth = {}
        for k in self.objects:
            path = self.path(k)
            if path[-1] != form['key']:
                raise N.Failure('snapshot_structure_unavailable', 'A containing form element is missing.')
            self.depth[k] = len(path)
        self.ordered = sorted(self.objects, key=self.depth.get)
        self.candidates = set()
        for k in self.ordered:
            path = self.path(k)
            if self.root_key in path and (spec.include_commands or not any(self.command(self.nodes[p]) for p in path)):
                self.candidates.add(k)
        self.errors = []
        self.cache = {}
        self.page_cache = {}
        self.decisions = {}
        self.page_checks = {}
        self.column_check = None

    def path(self, key):
        path = []
        while key in self.nodes:
            path.append(key)
            if key == self.form['key']:
                break
            key = self.parents.get(key)
        return path

    def address_path(self, key):
        path = tuple((p, self.nodes[p].get('handle')) for p in self.path(key))
        return path if path and all(handle for _, handle in path) and path[-1][0] == self.form['key'] else None

    @staticmethod
    def command(obj):
        return (obj.get('class') in ('Button', 'CIButton') or
                obj.get('class') == 'Group' and obj.get('type') in ('CommandBar', 'Popup'))

    def error(self, obj, prop, result, message=None):
        self.errors.append(dict(key=obj['key'], handle=obj.get('handle'), title=obj.get('title'), property=prop,
            code=result.get('code', 'value_unavailable'),
            error=message or result.get('error') or result.get('message') or 'The property could not be read.'))

    def read(self, key, prop, fn, slot, valid):
        obj = self.nodes[key]
        return N.property_value(self.S, obj, prop, fn, slot, valid, self.errors,
                                catch_operation=True, require_handle=True)

    def flag(self, key, prop):
        pair = (key, prop)
        if pair in self.cache:
            return self.cache[pair]
        obj = self.nodes[key]
        if (key == self.form['key'] or obj.get('class') not in N.FLAG_CLASSES[prop]
                or self.hidden_parent(key) or (prop != 'visible' and self.flag(key, 'visible')[0] is False)
                or (prop in ('enabled', 'readonly') and self.disabled_parent(key))
                or (prop == 'readonly' and self.flag(key, 'enabled')[0] is False)):
            value = '-', 'skipped'
        else:
            value = self.read(key, prop, getattr(self.S, 'tc_is_' + prop), prop, lambda v: type(v) is bool)
        self.cache[pair] = value
        return value

    def hidden_parent(self, key):
        return any(self.flag(p, 'visible')[0] is False for p in reversed(self.path(key)[1:-1]))

    def disabled_parent(self, key):
        from _report_settings_layout import service_ancestor
        return any(self.flag(p, 'enabled')[0] is False
                   for p in reversed(self.path(key)[1:-1])
                   if not service_ancestor(self.nodes[key], self.nodes[p], self.form, self.nodes))

    def related(self, key, prop, fn, slot, predicate, *, report=True):
        obj = self.nodes[key]
        try:
            result = fn(key, obj.get('handle')) if obj.get('handle') else {}
        except tc1c.OperationError as exc:
            result = exc.result()
        items = result.get(slot)
        if result.get('ok') and isinstance(items, list) and len(items) == 1:
            candidate = items[0]
            actual = self.nodes.get(candidate.get('key'))
            if actual and same_address(actual, candidate) and predicate(actual):
                return actual['key']
        if report:
            self.error(obj, prop, result, 'The related element could not be identified in this form.')
        return None

    def current_page(self, key, *, fresh=False):
        if not fresh and key in self.page_cache:
            return self.page_cache[key]
        page = self.related(key, 'current_page', self.S.tc_get_current_page, 'page',
                            lambda o: o.get('type') == 'Page' and self.parents.get(o['key']) == key,
                            report=not fresh)
        if not fresh:
            self.page_cache[key] = page
        return page

    def visible_decision(self, key):
        """True/False/None: effective visibility including current pages."""
        if key == self.form['key']:
            return True
        if key in self.decisions:
            return self.decisions[key]
        p = self.parents[key]
        previous = self.visible_decision(p)
        if previous is False:
            answer = False
        else:
            answer = previous
            if self.objects[key].get('type') == 'Page' and self.nodes[p].get('type') == 'Pages':
                group_visible = self.flag(p, 'visible')[0]
                current = self.current_page(p) if group_visible is True else None
                if group_visible is True:
                    self.page_checks[p] = current
                if current is not None and current != key:
                    answer = False
                elif current is None:
                    answer = None
            if answer is not False:
                value, status = self.flag(key, 'visible')
                if value is False:
                    answer = False
                elif status == 'error':
                    answer = None
        self.decisions[key] = answer
        return answer

    def selected(self):
        return [k for k in self.ordered if k in self.candidates and
                (not self.spec.visible_only or self.visible_decision(k) is not False)]

    def elements(self, selected, property_projection=None):
        data = {}
        for key in selected:
            obj = self.nodes[key]
            item = {k: obj.get(k) for k in ('key', 'handle', 'name', 'title', 'class', 'type')}
            item.update(obj)
            status = {}
            for prop in N.PROPERTIES:
                if prop not in self.spec.properties:
                    continue
                if property_projection is not None and prop not in property_projection.get(key, ()):
                    continue
                if prop in N.FLAGS:
                    value, state = self.flag(key, prop)
                elif (obj.get('class') == 'EditField' and obj.get('type') in self.S._batches.SCALAR_KINDS
                      and not self.S._table_owner(key) and not self.hidden_parent(key)
                      and self.flag(key, 'visible')[0] is not False):
                    value, state = self.read(key, prop, self.S.tc_get_data_presentation, prop, lambda v: isinstance(v, str))
                else:
                    value, state = None, 'skipped'
                item[prop], status[prop] = value, state
            item['_status'] = status
            data[key] = item
        return data

    def page_context(self, selected):
        relevant = {p for k in selected for p in self.path(k)}
        relevant.update(self.path(self.root_key))
        result = []
        for k in self.ordered:
            if k in relevant and self.nodes[k].get('type') == 'Pages' and self.flag(k, 'visible')[0] is True:
                result.append(dict(key=k, handle=self.nodes[k].get('handle'), current_page_key=self.current_page(k)))
        return result

    def interaction(self, selected, focus):
        S = self.S
        out = dict(current_key=None, current_in_scope=None, current_status='none',
                   input=None, choices=[], tables=[], documents=[])
        if not focus:
            return out
        if len(focus) != 1 or focus[0].get('key') not in self.nodes or not same_address(self.nodes[focus[0]['key']], focus[0]):
            self.error(self.form, 'current_element', {}, 'The focused element could not be identified.')
            out['current_status'] = 'unavailable'
            return out
        key = focus[0]['key']
        table = key if self.nodes[key].get('class') == 'Table' else S._table_owner(key)
        if table and any(k == table or S._table_owner(k) == table for k in selected):
            predicate = lambda o: o.get('class') == 'EditField' and S._table_owner(o['key']) == table
            column = self.related(table, 'current_column', S.tc_get_current_item, 'item', predicate)
            if column is None:
                out['current_status'] = 'unavailable'
                return out
            self.column_check = (table, column, predicate)
            key = column
            if key in selected:
                editing, _ = self.read(table, 'editing', S.tc_current_mode_is_edit, 'edit_mode', lambda v: type(v) is bool)
                out['tables'].append(dict(key=table, handle=self.nodes[table]['handle'],
                                          current_column_key=column, editing=editing))
            else:
                editing = None
        else:
            editing = None
        inside = key in selected
        out.update(current_key=key if inside else None, current_in_scope=inside, current_status='present')
        if not inside or (table and editing is not True):
            return out
        obj = self.nodes[key]
        if obj.get('type') == 'InputField':
            text, _ = self.read(key, 'edit_text', S.tc_get_edit_text, 'text', lambda v: isinstance(v, str))
            opened, _ = self.read(key, 'drop_list_open', S.tc_drop_list_is_open, 'open', lambda v: type(v) is bool)
            out['input'] = dict(key=key, handle=obj['handle'], edit_text=text, drop_list_open=opened)
            if opened is True:
                result = S.tc_get_choice_list(key, obj['handle'])
                if result.get('ok') and result.get('status') != 'unknown' and isinstance(result.get('items'), list):
                    out['choices'] = [dict(field_key=key, index=i, text=item['text']) for i, item in enumerate(result['items'])]
                else:
                    self.error(obj, 'choices', result)
        elif obj.get('type') == 'SpreadsheetDocumentField':
            area, _ = self.read(key, 'current_area', S.tc_get_current_area_address, 'address', lambda v: isinstance(v, str))
            editing, _ = self.read(key, 'editing', S.tc_current_mode_is_edit, 'edit_mode', lambda v: type(v) is bool)
            out['documents'].append(dict(key=key, handle=obj['handle'], current_area=area, editing=editing))
        return out

    def check_relations(self):
        for key, previous in self.page_cache.items():
            if self.current_page(key, fresh=True) != previous:
                raise N.Failure('snapshot_unstable', 'A page changed while reading the form.')
        if self.column_check:
            key, previous, predicate = self.column_check
            if self.related(key, 'current_column', self.S.tc_get_current_item, 'item', predicate, report=False) != previous:
                raise N.Failure('snapshot_unstable', 'The current table column changed while reading the form.')


def form_guard(S, form):
    modified = S.tc_current_modified(form['key'], form.get('handle'))
    focus = S.tc_get_current_element(form['key'], form.get('handle'))
    items = focus.get('item')
    if (not modified.get('ok') or type(modified.get('modified')) is not bool or not focus.get('ok')
            or not isinstance(items, list) or focus.get('current_status') == 'unavailable'
            or not items and focus.get('current_status') not in (None, 'none')):
        raise N.Failure('snapshot_state_unavailable', 'The form state could not be checked. Retry after the form finishes updating.')
    return modified['modified'], items


def _guard_signature(state):
    return state[0], [(o.get('key'), o.get('handle')) for o in state[1]]


def _global_edit_guard(S, c, form, window, objects):
    if S._window(c).get('key') != window:
        raise N.Failure('snapshot_unstable', 'The active window changed during table preparation.')
    try:
        S._batches.ensure_area_pending(S, c, form['key'])
        S._batches.ensure_pending(S, c, None)
    except (S._batches.Failure, S._CellEditFailure) as exc:
        raise N.Failure('other_input_pending', 'Finish or cancel pending input before including table rows.') from exc
    _, focus = form_guard(S, form)
    focused_tables = {o['key'] if o.get('class') == 'Table' else S._table_owner(o['key']) for o in focus}
    for obj in objects:
        if obj.get('class') != 'Table':
            continue
        if obj['key'] not in focused_tables:
            visible = S.tc_is_visible(obj['key'], obj.get('handle'))
            if visible.get('ok') and visible.get('visible') is False:
                continue
            if not visible.get('ok') or visible.get('visible') is not True:
                raise N.Failure('visibility_unavailable', 'The form table editing state could not be checked.')
        mode = S.tc_current_mode_is_edit(obj['key'], obj.get('handle'))
        if not mode.get('ok') or mode.get('edit_mode') is not False:
            raise N.Failure('row_edit_pending', 'Finish or cancel table editing before including table rows.')


def _details(S, c, result, data, spec, structure=None):
    if 'details' not in spec.properties:
        return False, _form_details.NONE
    policy = _form_details.execution.SETTINGS.form_details
    service = vars(c).get('_testpilot_service')
    names = {o.get('name') for o in result['elements'] if o.get('name')}
    explicit = spec.profile == 'custom'
    if spec.details_schema == _form_details.NONE:
        if explicit or spec.details_baseline_error:
            result['form_details'] = dict(complete=False, code='form_details_unavailable',
                error='The saved baseline did not capture form details.',
                **({'baseline_code': spec.details_baseline_error} if spec.details_baseline_error else {}))
        return False, _form_details.NONE
    if _form_details.disabled() or not service and policy == 'auto' and spec.details_schema is None:
        if explicit or spec.details_schema is not None:
            result['form_details'] = dict(complete=False, code='form_details_unavailable',
                                          error='The requested form details are disabled or the helper is unavailable.')
        return False, _form_details.NONE
    if not names:
        try:
            _, schema = _form_details.available(c, spec.details_schema)
        except _form_details.execution.Failure as exc:
            result['form_details'] = dict(complete=False, **_form_details.error_info(exc))
            return False, _form_details.NONE
        result['form_details'] = dict(complete=True, errors=[])
        for obj in data.values():
            obj['details'] = None
            obj['_status']['details'] = 'skipped'
        return True, schema
    schema = _form_details.enrich(S, c, result, schema=spec.details_schema, structure=structure)
    if schema is None:
        schema = _form_details.available_schema(c)
    status = result.get('form_details', {})
    if not status:
        result['form_details'] = status = dict(complete=False, code='form_details_unavailable',
                                              error='The requested form details were not read.')
    failures = {e.get('name') for e in status.get('errors', [])}
    truncated = []
    for row in result['elements']:
        obj = data[row['key']]
        value = row.get('details')
        obj['details'] = value
        partial = isinstance(value, dict) and value.get('choice_list_truncated') is True
        obj['_status']['details'] = ('error' if row.get('name') in failures else
                                      'partial' if partial else 'read' if isinstance(value, dict) else
                                      'error' if not status.get('complete') else 'skipped')
        if partial:
            truncated.append(row.get('name'))
    if truncated:
        status['coverage_complete'] = False
        status['truncated_choice_lists'] = truncated
    return schema != _form_details.NONE, schema


def _public_rows(S, data):
    rows = [{**{k: v for k, v in obj.items() if k != '_status'},
             'parent_key': S._collection_parent(obj['key'])} for obj in data.values()]
    columns = list(dict.fromkeys(k for row in rows for k in row))
    return [{k: row.get(k) for k in columns} for row in rows]


def prepare_capture(S, c, form, window, spec, *, expected_root=None, property_projection=None):
    """Return one fixed observation and its live presentation; no snapshot storage."""
    started = time.perf_counter()
    track = getattr(c, '_track', None)
    c._track = None
    effects = {}
    try:
        def discover():
            obs = Observer(S, c, form, spec, S._search_objects(c, form['key'], strict=True))
            if expected_root is not None and obs.root.get('handle') != expected_root:
                raise N.Failure('snapshot_root_unavailable', 'The saved root address has changed.')
            if not obs.root.get('handle'):
                raise N.Failure('snapshot_root_unavailable', 'The root address could not be confirmed.')
            return obs

        obs = discover()
        root_handle = obs.root['handle']
        selected = obs.selected()
        table_data = {}
        preparation_errors = []
        allowed = {}
        if spec.include_tables:
            targets = {k: obs.nodes[k] for k in selected if obs.nodes[k].get('class') == 'Table'}
            # Even without visible_only the target must not become hidden (or
            # move to another page) between preparation steps. A known initially
            # inactive page is not activated merely to read its selected rows.
            table_visibility = {k: (obs.flag(k, 'visible')[0], obs.visible_decision(k)) for k in targets}
            table_paths = {k: obs.address_path(k) for k in targets}
            allowed = {k: o for k, o in targets.items() if not spec.visible_only or obs.visible_decision(k) is True}
            for k in targets.keys() - allowed.keys():
                obj = targets[k]
                table_data[k] = dict(tables.target(obj), status='error', rows=None, row_count=None,
                                     selection_left=False, cursor_repositioned=False, row_activation_possible=False)
                preparation_errors.append(dict(tables.target(obj), property='rows', code='visibility_unavailable',
                                                error='The table could not be confirmed inside the visible scope.'))
            if allowed:
                _global_edit_guard(S, c, form, window, list(obs.objects.values()))

                def before_change(table, action):
                    fresh = discover()
                    target = fresh.objects.get(table['key'])
                    current_form = S._ref_live_object(c, form['key'])
                    if current_form:
                        N.observe_form(S, current_form)
                    current_visibility = ((fresh.flag(table['key'], 'visible')[0],
                                           fresh.visible_decision(table['key'])) if target else None)
                    if (not current_form or not same_address(form, current_form) or fresh.root.get('handle') != root_handle
                            or not target or not same_address(table, target) or table['key'] not in fresh.candidates
                            or table_paths[table['key']] is None or fresh.address_path(table['key']) != table_paths[table['key']]
                            or current_visibility != table_visibility[table['key']]
                            or current_visibility[0] is not True
                            or current_visibility[1] is None
                            or spec.visible_only and current_visibility[1] is not True
                            or any(fresh.page_checks.get(p) != obs.page_checks.get(p)
                                   for p in fresh.page_checks if p in obs.page_checks)):
                        raise N.Failure('snapshot_unstable', 'A table left the requested scope during preparation.')
                    _global_edit_guard(S, c, form, window, list(fresh.objects.values()))
                    table['selection_left'] = None
                    table['changes_started'] = True
                    table['last_action'] = action
                    effects[table['key']] = table

                native = S._state.get('rec_active') and S._state.get('rec_mode') == 'native' and track is not None
                with N.pause_table_recording(S, c, native):
                    prepared, errs = tables.prepare(S, c, form, allowed.values(), before_change=before_change,
                                                    structure=obs.nodes.values())
                table_data.update(prepared)
                preparation_errors.extend(errs)
                # A table callback may change other branches, pages or the form.
                after_prepare = discover()
                after_selected = after_prepare.selected()
                after_targets = {k: after_prepare.nodes[k].get('handle') for k in after_selected
                                 if after_prepare.nodes[k].get('class') == 'Table'}
                after_visibility = {k: (after_prepare.flag(k, 'visible')[0], after_prepare.visible_decision(k))
                                    for k in after_targets}
                after_allowed = {k for k in after_targets if not spec.visible_only or after_prepare.visible_decision(k) is True}
                if (after_prepare.root.get('handle') != root_handle or
                        after_targets != {k: o.get('handle') for k, o in targets.items()} or
                        table_paths != {k: after_prepare.address_path(k) for k in after_targets} or
                        table_visibility != after_visibility or
                        after_allowed != set(allowed) or obs.page_checks != after_prepare.page_checks):
                    raise N.Failure('snapshot_unstable', 'The requested table scope changed during preparation.')
                obs, selected = after_prepare, after_selected
                # Selection handlers can open an editor on their last step.
                _global_edit_guard(S, c, form, window, list(obs.objects.values()))
        before = form_guard(S, form) if spec.guarded else None
        if spec.include_tables:
            preparation_errors.extend(tables.read(S, table_data, spec.max_rows,structure=obs.nodes.values()))
            _snapshot_delivery.remember_table_effects(table_data.values())
        requested = property_projection(obs, selected) if property_projection is not None else None
        data = obs.elements(selected, requested)
        context = {}
        if 'pages' in spec.properties:
            context['pages'] = obs.page_context(selected)
        if 'interaction' in spec.properties:
            context.update(obs.interaction(set(selected), before[1]))
        scope = spec.descriptor()
        result_form = dict(form)
        if 'modified' in spec.properties:
            result_form['modified'] = before[0]
        result = dict(ok=True, form=result_form, elements=_public_rows(S, data),
                      observation=scope, **context)
        if spec.root_key:
            result['root'] = {k: v for k, v in obs.root.items() if k in ('key', 'handle', 'name', 'title', 'class', 'type')}
        result['filter'] = dict(visible_only=spec.visible_only, include_commands=spec.include_commands,
                                total_elements=len(obs.objects), returned_elements=len(data))
        if spec.include_tables:
            result['table_rows'] = [tables.public(t) for t in table_data.values()]
        captured = list(spec.properties)
        details_captured, details_schema = _details(S, c, result, data, spec, obs.objects.values())
        if not details_captured and 'details' in captured:
            captured.remove('details')
        scope['captured_properties'] = captured
        # Normalize after the optional details enrichment as well.
        result['elements'] = _public_rows(S, data)
        obs.check_relations()
        if allowed:
            _global_edit_guard(S, c, form, window, list(obs.objects.values()))
        after = form_guard(S, form) if spec.guarded else None
        latest_form = S._ref_live_object(c, form['key'])
        if latest_form:
            N.observe_form(S, latest_form)
        again = S._search_objects(c, form['key'], strict=True)
        if allowed and structure_signature(obs.objects.values()) == structure_signature(again):
            final = Observer(S, c, form, spec, again)
            if table_visibility != {k: (final.flag(k, 'visible')[0], final.visible_decision(k))
                                    for k in table_visibility}:
                raise N.Failure('snapshot_unstable', 'The table visibility changed while reading the form.')
        if (not latest_form or not same_address(form, latest_form) or
                structure_signature(obs.objects.values()) != structure_signature(again) or
                S._window(c).get('key') != window or
                before is not None and _guard_signature(before) != _guard_signature(after)):
            raise N.Failure('snapshot_unstable', 'The form changed while it was being read. Retry.')
        errors = preparation_errors + obs.errors
        details = result.get('form_details', {})
        complete = not errors and details.get('complete', True) and details.get('coverage_complete', True)
        result.update(complete=complete, errors=errors, seconds=round(time.perf_counter()-started, 4))
        related = {form['key'], obs.root_key}
        for k in data:
            related.update(obs.path(k))
        for slot in ('pages', 'tables', 'documents', 'errors'):
            for row in result.get(slot, []):
                related.update(row.get(p) for p in ('key', 'current_page_key', 'current_column_key') if row.get(p))
        if spec.include_tables:
            related.update(k for k, node in obs.nodes.items() if node.get('class')=='EditField'
                           and S._table_owner(k) in targets)
        anchors = {k: obs.nodes[k] for k in sorted(related - data.keys()) if k in obs.nodes}
        current = dict(elements=data, errors=errors, complete=complete, captured_at=N.now(), seconds=result['seconds'],
                       structural_coverage='verified', form_metadata=form, anchors=anchors, scoped=True,
                       spec=spec.stored(obs.root, _form_details.execution.SETTINGS.form_details, captured, details_schema),
                       options=tables.options(spec.include_tables, spec.max_rows), context=context)
        if 'modified' in spec.properties:
            current['context']['modified'] = before[0]
        if 'form_details' in result:
            current['context']['form_details'] = result['form_details']
        if spec.include_tables:
            current['tables'] = table_data
        return current, result
    except (N.Failure, OSError, RuntimeError) as exc:
        if not effects:
            raise
        failure = exc if isinstance(exc, N.Failure) else N.Failure('snapshot_read_failed', str(exc))
        failure.details['table_effects'] = [
            {k: v for k, v in obj.items() if k not in ('key', 'handle', 'rows', '_selection_count')}
            for obj in effects.values()
        ]
        raise failure
    finally:
        c._track = track
