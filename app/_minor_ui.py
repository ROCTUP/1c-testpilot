"""Shared admission and exact UI observations for small composed actions.

The legacy native handlers keep their contracts. These helpers are used only
for the new, explicitly requested workflows, including their semantic replay.
"""
from contextlib import nullcontext
from contextvars import ContextVar
from types import SimpleNamespace
import time

import guids as G
import tc1c
import _checks
import _check_observation as O
import _element_observation as E
import _field_batches as B
import _form_observation as F
import _find_pages
import _row_navigation as N
import _report_settings_layout as RL
import _selection_proof as P
import _snapshots
import _ui_operations as U


# Only the verified standard Marks workflow can supply this row witness.
MARK_ROW = ContextVar('testpilot_verified_mark_row', default=None)
NATIVE_FORM_GROUP = ContextVar('testpilot_native_form_group', default=False)


def fail(code, message, **details):
    raise U.Failure(code, message, **details)


def has_date(arguments):
    def contains(value):
        value = B.plain(value)
        if isinstance(value, dict):
            return value.get('date') is not None or any(
                contains(value.get(k)) for k in ('filters', 'conditions'))
        return isinstance(value, (list, tuple)) and any(contains(v) for v in value)
    return any(contains(arguments.get(k)) for k in ('filters', 'conditional_appearance', 'conditional_updates'))


def multiline(index):
    return isinstance(index, str) and '\n' in index


def new_selection(action,args):
    if action=='select_values' or action=='select_value' and args.get('search_in_choice') is True:
        return True
    def entries(items):
        for v in items if isinstance(items,list) else ():
            item=B.plain(v)
            if isinstance(item,dict):
                select=B.plain(item.get('select'))
                if isinstance(select,dict) and ('values' in select or select.get('search_in_choice') is True):
                    return True
        return False
    if action=='set_fields':
        return entries(args.get('entries'))
    if action=='set_row_values':
        return entries(args.get('cells'))
    if action=='add_rows':
        rows=args.get('rows')
        return isinstance(rows,list) and any(entries(B.plain(v).get('cells')) for v in rows if isinstance(B.plain(v),dict))
    return False


def strict_address(S, action, args, key=None, obj=None):
    if action == 'clear_list_search' and args.get('search_field') is not None:
        return True
    if action in ('get_report_settings','set_report_settings'):
        return True
    if new_selection(action,args):
        return True
    if action == 'set_check':
        return args.get('checked') is not None
    if action == 'select_rows' or action == 'set_list_settings' and has_date(args):
        return True
    if action == 'execute_choice_from_menu' and multiline(args.get('index')):
        key = key or args.get('key') or (obj or {}).get('key')
        return bool(key and S._key_class(key) in ('Group','Decoration','Table','Additional','EditField','ContextMenu') and
                    (obj or {}).get('type') != 'SpreadsheetDocumentField')
    return False


def public_error(action, args):
    if action == 'set_check' and args.get('checked') is not None and type(args['checked']) is not bool:
        return dict(ok=False, code='invalid_arguments', error='checked must be a boolean.')
    if action == 'select_rows':
        if args.get('direction') not in ('up', 'down'):
            return dict(ok=False, code='invalid_arguments', error='direction must be up or down.')
        n, include = args.get('count'), args.get('include_current')
        if n is not None and (type(n) is not int or not 1 <= n <= 10000):
            return dict(ok=False, code='invalid_arguments', error='count must be an integer from 1 to 10000, or null.')
        if include is not None and type(include) is not bool:
            return dict(ok=False, code='invalid_arguments', error='include_current must be a boolean.')
    return None


def pending_choice():
    return dict(ok=False,code='choice_type_pending',
                error='Finish or explicitly cancel the existing value type choice before this action.')


def minimum(S, action, args, *, key=None, kind=None, context=False):
    """(minimum version, whether the newly added mode needs a known version)."""
    if action == 'clear_list_search' and args.get('search_field') is not None:
        return '8.3.16', True
    if action in ('expand', 'collapse') and (kind == 'Group' or S._key_class(key or args.get('key')) == 'Group'):
        return '8.3.6', False
    if action == 'set_check' and args.get('checked') is not None:
        key = key or args.get('key')
        if key is not None:
            return ('8.3.6' if S._table_owner(key) else '8.3.12'), True
        return '8.3.6', True
    if action == 'select_rows':
        return '8.3.6', True
    if new_selection(action,args):
        return '8.3.12', True
    if action in ('get_report_settings','set_report_settings'):
        return '8.3.12', True
    if action == 'set_list_settings' and has_date(args):
        return '8.3.12', True
    if action == 'execute_choice_from_menu':
        if context:
            return '8.3.8', True
        if kind == 'SpreadsheetDocumentField':
            return '8.3.25', False
    return None, False


def version_error(S, c, action, args, *, key=None, kind=None, context=False, published=False):
    floor, strict = minimum(S, action, args, key=key, kind=kind, context=context)
    if floor is None:
        return None
    version = E.version(c)
    current = version or (E.BASE_VERSION if strict else S._vt(S._conn_ver(c)))
    if published and S._execution.get() is None and S._TARGET:
        target = S._vt(S._TARGET)
        if target and target < current:
            current = target
    if current and current < S._vt(floor):
        if strict and version is None:
            return dict(ok=False, code='unsupported_platform_version', available_since=floor,
                        connected_version=None, error='This action requires a known platform version of at least ' + floor +
                        '. Specify the actual platform version when connecting.')
        connected = '.'.join(str(v) for v in current) if version is None or current != version else c.platform_version
        return S._version_refusal('tc_' + action, floor, connected)
    return None


def error(exc):
    if isinstance(exc, B.Failure):
        return dict(ok=False, **B.error(exc))
    if isinstance(exc, N.Refusal):
        return dict(exc.result)
    if isinstance(exc, (tc1c.CommandNotSentTimeout, TimeoutError)):
        return dict(ok=False, code='ui_operation_timeout', error=str(exc))
    return U.result_error(exc)


def safe(c):
    scope = tc1c.UI_COMPOSITION.get()
    return (not getattr(c, '_pending', 0) and not getattr(c, '_pending_uncertain', False)
            and not getattr(c, '_interrupted', False) and not getattr(c, '_ui_action_unsettled', None)
            and not ('s' in vars(c) and c.s is None)
            and not (scope and (scope.pair is not None or scope.unknown))
            and (getattr(c, '_io_deadline', None) is None or time.monotonic() < c._io_deadline))


def composed(S, c, action, args, operation, *, seconds=180, context=False, allow_type_session=False):
    """Run under the existing connected request's ownership and pair accounting.

    A sequence already has a Scope; never restart its counters or deadline.
    Standalone raw/Client/MCP calls get the same Scope and sticky barrier.
    """
    bad = public_error(action, args) or version_error(S, c, action, args, context=context, published=True)
    if bad:
        return bad
    if getattr(c,'_selection_type_session',None) and not allow_type_session:
        return pending_choice()

    def run(scope):
        try:
            result = operation(scope)
        except Exception as exc:
            result = error(exc)
        if scope.pair is not None:
            scope.unknown = True
            result.update(ok=False, outcome_unknown=True, reconnect_required=True, unsettled_native_action={
                'method': scope.pair.guid, 'key': scope.pair.key, 'kind': scope.pair.kind})
            result.setdefault('code', 'ui_action_unsettled')
            result.setdefault('error', 'The last native action pair is unresolved.')
        elif scope.unknown:
            result['outcome_unknown']=True
            if result.get('ok'):
                result.update(ok=False, code='ui_effect_unknown', error='An action effect is not confirmed.')
        return result

    existing = tc1c.UI_COMPOSITION.get()
    if existing is not None:
        if existing.c is not c:
            return dict(ok=False, code='connection_changed', error='The operation belongs to another connection.')
        return run(existing)
    pool, state = S._connection_pool(), S._state.data()
    try:
        with pool.lock:
            entry = next((e for e in pool.entries.values() if e.state is state), None)
            if entry is None and pool.entries:
                fail('connection_changed', 'The original connection is no longer available.')
        deadline = time.monotonic() + seconds
        previous = getattr(c, '_io_deadline', None)
        if previous is not None:
            deadline = min(deadline, previous)
        request = U.Request(action, dict(args), 'off', (), deadline)
        request.witness = _checks.Admission(pool, entry, state, c, getattr(c, 's', None),
                                             getattr(c, '_transport_epoch', 0), getattr(c, 'sess', None),
                                             min(deadline, time.monotonic()+pool.wait_timeout))
        # Dispatch/replay normally owns the connection lock and state binding.
        # Unbound raw handlers also work, with the existing Pool lock path.
        access = (nullcontext() if S._state.current.get() is state else
                  pool.use(entry, action=action, timeout=max(0, deadline-time.monotonic())))
        with access, U.scoped(S, request) as scope:
            scope.start_step(action, args)
            return run(scope)
    except Exception as exc:
        return error(exc)


def pair(S, c, guid, obj, *, middle=b'', pad=None):
    for kind in ('action', 'commit'):
        kw = {} if pad is None else {'pad': pad}
        result = c.send_cmd(guid, obj['key'], handle=obj['handle'], kind=kind, middle=middle, **kw)
        B.require_result(result)
    return dict(ok=True, target=obj['key'])


def native_pair(S, c, action, guid, key, handle, *, middle=b'', group_readback=False):
    """One phase barrier and recording boundary for direct calls and XML replay."""
    def operation(scope):
        obj = scope.live(dict(key=key, handle=handle))
        if guid == G.DELETE_VIEW_STATUS_ITEM and (obj.get('class'),obj.get('type')) != (
                'Additional','ViewStatusRepresentation'):
            fail('unsupported_element_type', 'Address a view-status addition to delete an item.')
        with U.recording(scope, action, paired=True):
            track = getattr(c,'_track',None)
            if track is not None and S._state.get('rec_active'):
                form_key = B.native_owner(S,key)
                form_name = scope.known.get(form_key,{}).get('form_name')
                if form_name:
                    track.append((U.RECORD_FORM,form_key,form_name.encode('utf-8'),'action'))
            if group_readback:
                return set_group_state(scope, guid, obj)
            return pair(S, c, guid, obj, middle=middle)

    return composed(S, c, action, dict(key=key, handle=handle), operation)


def opened_value(collapsed):
    # CurrentOpened supplies the collapsed flag on the native wire.
    return not collapsed if type(collapsed) is bool else None


def group_readback(S, c):
    version = E.version(c)
    if S._execution.get() is None and S._TARGET and version:
        version = min(version, S._vt(S._TARGET))
    return (S.READBACK and not NATIVE_FORM_GROUP.get() and version is not None
            and version >= S._vt('8.3.16') and E.available(S,c,G.CURRENT_OPENED))


def _group_flags(target, *, refresh=True):
    try:
        return target.flags(refresh=refresh)
    except U.Failure as exc:
        if exc.code not in ('target_hidden','target_disabled','inactive_page','page_state_unavailable',
                            'unsupported_platform_version'):
            raise
    except _checks.Failure as exc:
        if exc.code not in ('value_unavailable','page_state_unavailable'):
            raise
    except tc1c.OperationError as exc:
        if exc.status not in (8,9,10,11,17):
            raise
    target.scope.guard()
    return None


def _group_opened(obs, obj):
    try:
        return opened_value(obs.flag(obj,G.CURRENT_OPENED))
    except _checks.Failure as exc:
        if exc.code != 'value_unavailable':
            raise
    except tc1c.OperationError as exc:
        if exc.status not in (8,9,10,11,17):
            raise
    return None


def set_group_state(scope, guid, obj):
    """Keep the native attempt when the optional, exact observation is unavailable."""
    S, c = scope.S, scope.c
    wanted = guid == G.EXPAND_GROUP
    fallback = dict(opened=None, changed=None)
    if obj.get('type') != 'UsualGroup':
        return dict(pair(S,c,guid,obj), **fallback)
    try:
        target = Target(scope, obj['key'], obj['handle'], cls='Group')
    except U.Failure as exc:
        if exc.code != 'current_form_unavailable':
            raise
        active = scope.active()
        forms = scope.forms_of(active)
        if len(forms) > 1 and any(x['key'] == B.owner(S,obj['key']) for x in forms):
            return dict(pair(S,c,guid,obj), **fallback)
        raise
    with scope.probe():
        before_flags = _group_flags(target,refresh=False)
        before = _group_opened(before_flags,obj) if before_flags is not None else None
    scope.refused_pair = None
    refusal = None
    try:
        with scope.final_guard(guid,obj,target.refresh,verified_receiver=True):
            result = pair(S,c,guid,obj)
    except tc1c.OperationError as exc:
        if (exc.status != 11 or scope.refused_pair != (guid,obj['key'],obj['handle'])
                or scope.pair is not None or before is not wanted):
            raise
        refusal = exc
        result = dict(ok=True,target=obj['key'])
    try:
        with scope.probe():
            after_flags = _group_flags(target)
            after = _group_opened(after_flags,obj) if after_flags is not None else None
            target.refresh()
    except Exception as exc:
        if refusal is not None:
            raise
        result.update(error(exc),ok=False,target=obj['key'],submitted=True)
        after = None
    if refusal is not None and after is not wanted:
        raise refusal
    result.update(opened=after, changed=before != after if None not in (before,after) else None)
    if before is not None or after is not None:
        result.update(observed=dict(kind='opened'),value_before=before,value_after=after)
    if after is not None and after is not wanted:
        result.update(ok=False,submitted=True,code='group_state_not_reached',
                      error='The form group did not reach the requested state.')
    return result


def same(a, b):
    return O.same(a, b) and all(a.get(k) == b.get(k) for k in ('class', 'type', 'name'))


class Target:
    """Pinned managed-form context; checks actual lineage, pages and editing state."""
    def __init__(self, scope, key, handle, *, cls=None):
        self.scope, self.S, self.c = scope, scope.S, scope.c
        if not key or not handle:
            fail('ref_unavailable', 'Find the element again; its original key and handle are required.')
        try:
            tc1c.validate_address(key, handle)
        except ValueError:
            fail('invalid_arguments', 'Use the complete original element address.')
        ancestors = tuple((k, h) for k in _find_pages.path(key)[:-1] if (h := F.expected_handle(k)))
        prior = scope.step_proofs.get((key,handle))
        if prior is not None:
            lineage = dict(scope.step_lineages.get(key,()))
            if any(k in lineage and lineage[k]!=h for k,h in ancestors):
                fail('ref_unavailable','The original element ancestry changed.')
            ancestors = tuple(dict((*lineage.items(),*ancestors)).items())
        bound = U.BoundAddress(key, handle, prior if prior is not None else (0,)*len(_find_pages.path(key)), ancestors)
        self.obj = scope.live(bound)
        if cls is not None and self.obj.get('class') != cls:
            fail('unsupported_element_type', 'The addressed object must be a ' + cls + '.')
        owner = B.owner(self.S, key)
        if not owner:
            fail('unsupported_element_type', 'The element must belong to a managed form.')
        # The receiver lookup has just read its complete ancestry.
        self.form = scope.known.get(owner) or scope.lookup(owner)
        if not self.form or not self.form.get('handle'):
            fail('form_unavailable', 'The original managed form is unavailable.')
        self.window = scope.active()
        self.pinned = scope.pin_address(self.obj)
        self.form_address = scope.pin_address(self.form)
        self.path = [dict(scope.known[k]) for k in _find_pages.path(key)
                     if k in scope.known and k.startswith(owner + '.')]
        self.refresh()

    def refresh(self):
        scope = self.scope
        scope.guard()
        active = scope.active()
        if not same(active, self.window) or self.S._collection_parent(self.form['key']) != active['key']:
            fail('inactive_form', 'The original form is not the active work form.')
        forms = scope.forms_of(active)
        if len(forms) != 1 or not same(forms[0], self.form) or self.form.get('form_name') in (None, 'MessageBox', 'ErrorWindow'):
            fail('current_form_unavailable', 'The original, unique working form could not be confirmed.')
        # Both the window descriptor and its direct form collection are
        # fresh observations from this guard. Reuse them only within this
        # guard instead of enumerating every open window and the form twice.
        self._roots = {active['key']: active}
        self._lookup_cache = {active['key']: active, self.form['key']: forms[0]}
        current = scope.live(self.pinned, roots=self._roots, cache=self._lookup_cache)
        if not same(self.obj, current):
            fail('ref_unavailable', 'The original element was rebuilt. Find it again.')
        if not same(scope.known.get(self.form['key']), self.form):
            fail('ref_unavailable', 'The original form changed.')
        for node in self.path:
            if not same(scope.known.get(node['key']), node):
                fail('ref_unavailable', 'A container of the original target changed.')
        return current

    def observe(self, *, full=False):
        self.refresh()
        obs = self.scope.observation()
        obs.form_obj, obs.window = self.form, self.window
        if full:
            objects = self.scope.structure(self.form['key'])
            obs.nodes = {o['key']: o for o in objects}
            obs.nodes[self.form['key']] = self.form
            if self.obj['key'] not in obs.nodes and not self.obj['key'].endswith('.ContextMenu'):
                fail('ref_unavailable', 'The element is not in its original form.')
        else:
            obs.nodes = dict(self.scope.known)
        return obs

    def flags(self, *, writable=False, refresh=True, group_readonly=True):
        obs = self.observe() if refresh else self.scope.observation()
        if not refresh:
            obs.form_obj, obs.window, obs.nodes = self.form, self.window, dict(self.scope.known)
        S, c = self.S, self.c
        for node in self.path:
            cls, kind = node.get('class'), node.get('type')
            if cls == 'Group' and kind is None:
                fail('page_state_unavailable', 'The type of a containing group is unknown.')
            if kind == 'Page':
                group = obs.nodes.get(S._collection_parent(node['key']))
                if not group or group.get('type') != 'Pages' or not O.same(obs.page(group), node):
                    fail('inactive_page', 'The addressed element is on an inactive page.')
            for prop, guid, allowed, code in (
                    ('visible', G.CURRENT_VISIBLE, True, 'target_hidden'),
                    ('enabled', G.CURRENT_ENABLE, True, 'target_disabled'),
                    ('readonly', G.CURRENT_READONLY, False, 'readonly')):
                # CurrentReadOnly of a layout group is not necessarily
                # inherited by an editable field. Selection checks the
                # effective native state of the actual field/table instead.
                if prop == 'readonly' and (not writable or cls=='Group' and not group_readonly):
                    continue
                if prop in ('enabled', 'readonly') and RL.service_ancestor(self.path[-1], node, self.form, obs.nodes):
                    continue
                if cls not in _snapshots.FLAG_CLASSES[prop]:
                    continue
                if not E.available(S, c, guid, '8.3.4' if cls == 'Button' else None):
                    fail('unsupported_platform_version', 'A required element state is unavailable on this platform.')
                if obs.flag(node, guid) is not allowed:
                    fail(code, 'The target or a containing element is not available for this action.', blocker=dict(node))
        if E.version(c) and E.version(c) >= (8, 3, 25):
            if not obs.flag(self.form, G.CURRENT_ENABLE):
                fail('target_disabled', 'The original form is disabled.')
            if writable and obs.flag(self.form, G.CURRENT_READONLY):
                fail('readonly', 'The form restricts editing; the target cannot be verified as writable.')
        return obs

    def pending(self, *, own_column=None, refresh=True, clean_table=None):
        """Do not discard tracked input merely because its focus moved away."""
        S, c = self.S, self.c
        if refresh:
            self.refresh()
        N._pending(S, c, SimpleNamespace(nodes={}, chain=[self.window]), self.form, recognize_moved_loss=True)
        obs = self.scope.observation()
        current = O.descriptor(obs.native(G.FORM_GET_CURRENT_ITEM,self.form,middle=S.RC),
                               G.FORM_GET_CURRENT_ITEM,self.form['key'])
        if current is None:
            return
        if B.owner(S,current['key']) != self.form['key']:
            fail('input_state_unavailable','The current editor belongs to a different form.')
        table_key = current['key'] if current.get('class') == 'Table' else S._table_owner(current['key'])
        if table_key and clean_table == table_key:
            return  # The caller has just verified this exact table is not editing.
        live = self.scope.lookup(current['key'], self._roots, self._lookup_cache)
        if not O.same(live,current):
            fail('input_state_unavailable','The current editor could not be identified.')
        if table_key:
            table = self.scope.lookup(table_key, self._roots, self._lookup_cache)
            if not table:
                fail('input_state_unavailable', 'The active row editor could not be identified.')
            if obs.flag(table, G.CURRENT_MODE_IS_EDIT):
                column = O.descriptor(obs.native(G.GET_CURRENT_ITEM, table, middle=S.RC), G.GET_CURRENT_ITEM, table['key'])
                if own_column is None or not O.same(column, own_column):
                    fail('row_edit_pending', 'Finish or explicitly cancel the existing row editor first.')
        elif current.get('type') == 'InputField':
            edit, accepted = obs.text(current, 'edit_text'), obs.text(current, 'presentation')
            if edit != accepted and not (isinstance(edit, str) and isinstance(accepted, str) and S._numeric_equivalent(edit, accepted)):
                fail('input_pending', 'Finish or explicitly cancel the existing field input first.')
        elif current.get('type') == 'SpreadsheetDocumentField':
            if not E.available(S, c, G.CURRENT_MODE_IS_EDIT_FIELD) or obs.flag(current, G.CURRENT_MODE_IS_EDIT_FIELD):
                fail('input_pending', 'Finish or explicitly cancel the spreadsheet editor first.')
        elif current.get('type') in ('TextDocumentField', 'FormattedDocumentField', 'HTMLDocumentField'):
            fail('edit_state_unavailable', 'Finish document input and focus a normal form element first.')


class Checkbox:
    def __init__(self, target):
        self.target = target
        self.S, self.c, self.scope = target.S, target.c, target.scope
        self.obj = target.obj
        if self.obj.get('type') != 'CheckBoxField':
            fail('unsupported_element_type', 'checked requires a checkbox field.')
        target.flags(writable=True, group_readonly=False)
        table = self.S._table_owner(self.obj['key'])
        self.table = self.scope.lookup(table) if table else None
        self.columns = []
        if table:
            if not self.table or not self.table.get('handle'):
                fail('ref_unavailable', 'The original checkbox table is unavailable.')
            self.columns = [o for o in self.scope.structure(table) if o.get('class') == 'EditField'
                            and self.S._table_owner(o['key']) == table]
            if sum(o.get('name') == self.obj.get('name') for o in self.columns) != 1:
                fail('ambiguous_column', 'The checkbox column name is not unique.')
            self.direct = self.S._collection_parent(self.obj['key']) == table
            self.native = E.available(self.S, self.c, G.GET_CURRENT_ROW)
            proof = MARK_ROW.get()
            self.mark_proof = proof if (proof and target.form.get('form_name') in (
                'ОбщаяФорма.ВводЗначенийСпискомСФлажками','CommonForm.InputValuesAsListWithCheckboxes') and
                self.table.get('name')=='Список' and self.obj.get('name')=='СписокПометка' and
                O.same(proof[0],self.table) and O.same(proof[1],self.obj) and
                proof[2].get('name')=='СписокЗначение' and
                any(O.same(proof[2],col) for col in self.columns)) else None
            if not self.direct and not self.native and self.mark_proof is None:
                fail('column_read_unavailable', 'The grouped checkbox column has no independent current-row value.')
        target.pending(own_column=self.obj if table else None)
        self.identity = None
        self.witness = None
        self.indexed = None
        self.check_value = None

    def optional_cell(self, table, column):
        try:
            return P.current_cell(self.S,self.c,table,column,raw_value=True,exact_receiver=True)
        except tc1c.OperationError as exc:
            if exc.status not in (8,10,11,12,13,17):
                raise
        except B.Failure as exc:
            if exc.code!='value_unavailable':
                raise
        return None

    def read(self, *, initial=False):
        S, c, obj = self.S, self.c, self.obj
        obs = self.target.observe()
        if self.table is None:
            return obs.text(obj)
        table = self.table
        mark_proof=getattr(self,'mark_proof',None)
        current = O.descriptor(obs.native(G.GET_CURRENT_ITEM, table, middle=S.RC), G.GET_CURRENT_ITEM, table['key'])
        def same_column(actual):
            return O.same(actual,obj) or (mark_proof is not None and not self.direct and
                                          O.same(actual,mark_proof[2]) and
                                          S._collection_parent(obj['key'])==S._collection_parent(actual['key']))
        if not same_column(current):
            fail('column_not_current', 'Activate the checkbox column before setting its state.')
        # A named-cell reply must identify the actual requested receiver and
        # column. Grouped columns additionally need the independent row.
        actual = P.current_cell(S, c, table, obj['name'], exact_receiver=True)
        if mark_proof is not None:
            _,_,value,expected = mark_proof
            if S._input_current(c,self.target.form) not in (table['key'],obj['key'],value['key']):
                fail('column_not_current','The original checkbox table is not focused.')
            rows = P.collection(S,c,table,exact_receiver=True)
            if (len(rows)!=1 or {k:v for k,v in rows[0].items() if k!=obj['title']}!=expected or
                    P.current_cell(S,c,table,value['name'],raw_value=True,exact_receiver=True)!=expected.get(value['title']) or
                    B.checkbox_state(P.plain(rows[0].get(obj['title'])))!=B.checkbox_state(actual)):
                fail('current_row_changed','The independently selected checkbox row or mark changed.')
            self.target.refresh()
            again = O.descriptor(self.scope.observation().native(G.GET_CURRENT_ITEM, table, middle=S.RC),
                                 G.GET_CURRENT_ITEM, table['key'])
            if not same_column(again):
                fail('column_not_current','The current checkbox column changed.')
            return actual
        titles = [col.get('title') for col in self.columns]
        witness = {}
        indexed = {}
        if self.native:
            raw = obs.native(G.GET_CURRENT_ROW, table, middle=S.RC)
            try:
                rows = tc1c.decode_complete_rows(raw, current=True, expected_receiver=table['key'])
            except ValueError:
                fail('current_row_unavailable', 'The current checkbox row could not be read.')
            title = obj.get('title')
            if len(rows) != 1 or not title or titles.count(title) != 1 or title not in rows[0]:
                fail('column_read_unavailable', 'The checkbox column is not unambiguous in the current-row reply.')
            if B.checkbox_state(P.plain(rows[0][title])) != B.checkbox_state(actual):
                fail('column_read_unavailable', 'The cell and independent current-row value disagree.')
            witness = {k: v for k, v in rows[0].items() if k != title}
        else:
            # Without a native current-row descriptor, a *direct* exact
            # column is readable; never substitute a grouped neighbour.
            for col in self.columns:
                if col['key'] == obj['key'] or S._collection_parent(col['key']) != table['key']:
                    continue
                if titles.count(col.get('title')) != 1:
                    continue
                value = self.optional_cell(table,col['name'])
                if value is not None:
                    witness[col['name']] = value
            # A current row can also be observed through its selected
            # collection. Never select anything merely to get that witness.
            # Preserve multiplicity and omit only the editable flag column.
            try:
                selected=P.collection(S,c,table,exact_receiver=True)
            except tc1c.OperationError as exc:
                if exc.status not in (8,10,11,12,13,17):
                    raise
                selected=None
            except B.Failure as exc:
                if exc.code!='rows_unavailable':
                    raise
                selected=None
            title=obj.get('title')
            selection_witness=None if selected is None else P.multiset(
                [{k:v for k,v in r.items() if k!=title} for r in selected])
            if selected is not None and len(selected)==1 and title and titles.count(title)==1:
                direct_cols=[col for col in self.columns if col['name'] in witness]
                if direct_cols and all(selected[0].get(col['title'])==witness[col['name']] for col in direct_cols):
                    if title in selected[0] and B.checkbox_state(P.plain(selected[0][title]))!=B.checkbox_state(actual):
                        fail('column_read_unavailable','The selected current row and the checkbox cell disagree.')
            witness=(witness,selection_witness)
            if any(S._collection_parent(col['key'])!=table['key'] for col in self.columns):
                # Grouped column indices are useful as independent sequential
                # witnesses, not as a mapping to technical column names.
                for i in range(len(self.columns)):
                    value=self.optional_cell(table,i)
                    if value is not None:indexed[i]=value
        identity = P.row_id(S, c, table['key'])
        self.target.refresh()
        if initial:
            self.identity, self.witness = identity, witness
            self.indexed, self.check_value = indexed, B.checkbox_state(actual)
        elif (self.identity is not None and identity != self.identity or
              self.identity is None and witness != self.witness):
            fail('current_row_changed', 'The original checkbox row could not be confirmed after the action.')
        if not initial and self.identity is None:
            changes=[i for i in set(indexed)|set(self.indexed) if indexed.get(i)!=self.indexed.get(i)]
            if changes:
                try:
                    same_flag=(len(changes)==1 and self.check_value!=B.checkbox_state(actual)
                               and B.checkbox_state(P.plain(self.indexed[changes[0]]))==self.check_value
                               and B.checkbox_state(P.plain(indexed[changes[0]]))==B.checkbox_state(actual))
                except (B.Failure,KeyError):
                    same_flag=False
                if not same_flag:
                    fail('current_row_changed','Independent current-cell values changed during checkbox input.')
        # Recheck the current column after a possible helper round trip.
        obs = self.scope.observation()
        again = O.descriptor(obs.native(G.GET_CURRENT_ITEM, table, middle=S.RC), G.GET_CURRENT_ITEM, table['key'])
        if not O.same(again, obj):
            fail('column_not_current', 'The current checkbox column changed.')
        return actual


def set_check(S, c, key, handle, checked):
    args = dict(key=key, handle=handle, checked=checked)

    def operation(scope):
        target = Target(scope, key, handle, cls='EditField')
        with B.observations(c):
            checkbox = Checkbox(target)
        track = getattr(c, '_track', None)
        locator=None
        if track is not None:
            locator=dict(form_name=target.form['form_name'],path=target.obj['key'][len(target.form['key']):])
            if not locator['form_name'] or not locator['path']:
                fail('recording_incomplete','The checkbox has no stable relative form locator.')
        native = B.begin_record(S, c, 'set_check') if track is not None else None
        start = len(track) if track is not None else None
        token = B._NATIVE_RECORD_OWNER.set(c) if native is not None else None
        result = None
        before = None

        def verify_toggle():
            target.flags(writable=True, group_readonly=False)
            target.pending(own_column=target.obj if checkbox.table else None)
            if B.checkbox_state(checkbox.read()) != B.checkbox_state(before):
                fail('checkbox_state_changed', 'The checkbox state changed before the requested toggle.')

        def toggle():
            with scope.final_guard(G.SET_CHECK, target.obj, verify_toggle):
                return pair(S, c, G.SET_CHECK, target.obj)

        try:
            # Native composite recording must be paused BEFORE a possible
            # helper row-identity query. The source locator is already pinned.
            with B.observations(c):
                before=checkbox.read(initial=True)
                B.checkbox_state(before)
            S._action_observation.prepare(c, 'set_check')
            result = B.apply_checked_state(S, c, dict(target.obj, checked=checked), before,
                                           checkbox.read, toggle, guarded=True,record_locator=locator)
            result['target'] = key
        except Exception as exc:
            result = dict(error(exc), target=key, value_before=before, verified=None, changed=None)
            if track is not None:
                del track[start:]
                U.record_loss(scope, 'set_check')
                result['recording_complete'] = False
        finally:
            if token is not None:
                B._NATIVE_RECORD_OWNER.reset(token)
            if native is not None:
                if safe(c):
                    B.finish_record(S, c, native, 'set_check', result)
                else:
                    U.record_loss(scope, 'set_check')
                    result['recording_complete'] = False
        return result

    return composed(S, c, 'set_check', args, operation)

