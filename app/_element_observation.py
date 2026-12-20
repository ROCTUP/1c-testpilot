"""Passive, attempt-local evidence for optional element observations.

The ordinary getters and checks retain their native/legacy contracts. These
readers never move the focus, change a page, select a row or finish an editor.
"""
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
import re
import time

import guids as G
import tc1c
import _checks as C
import _check_observation as O
import _check_matching as M
import _code_execution as E
import _form_observation as F
import _snapshots as N
import _refs
import _find_pages


STATE_ACTIONS = {'is_visible': 'visible', 'is_enabled': 'enabled', 'is_readonly': 'readonly'}
FLAGS = frozenset(STATE_ACTIONS.values())
FIND_ACTIONS = frozenset(('find_object', 'find_objects'))
OPTIONS = {
    **{a: ('effective',) for a in STATE_ACTIONS},
    'read_fields': ('effective',),
    'find_object': ('visible_only', 'require_unique'),
    'find_objects': ('visible_only',),
    'get_current_element': ('details', 'include_row'),
}
ATTEMPT_SECONDS = 180  # Same soft read-start budget as the existing table scan.
BASE_VERSION = (8, 3, 3)


def public_error(action, args):
    if not isinstance(action, str):
        return None
    if any(args.get(name) is not None and name not in OPTIONS.get(action, ())
           for name in ('effective', 'require_unique', 'include_row')):
        return dict(ok=False, code='invalid_arguments', error='Use only the options of the selected action.')
    for name in OPTIONS.get(action, ()):
        if args.get(name) is not None and type(args[name]) is not bool:
            return dict(ok=False, code='invalid_arguments', error=name + ' must be a boolean.')
    if action == 'find_objects' and args.get('cursor') is not None and args.get('visible_only') is True:
        return dict(ok=False, code='invalid_cursor_arguments', error='Pass cursor without search filters or limit.')
    return None


def enhanced(action, args):
    if action == 'get_element_actions':
        return True
    if action == 'read_fields':
        props = args.get('properties') or ('text',)
        return (args.get('effective') is True and isinstance(props, (list, tuple))
                and any(isinstance(p, str) and p in FLAGS for p in props))
    return any(args.get(k) is True for k in OPTIONS.get(action, ()))


def version(client):
    """The intro's default is not a discovered version of an external client."""
    value = getattr(client, 'platform_version', None)
    if isinstance(value, str) and re.fullmatch(r'\d+\.\d+\.\d+(?:\.\d+)?', value):
        return tuple(int(x) for x in value.split('.')[:3])
    return None


def available(S, client, guid, minimum=None):
    declared = S.GUID_MIN_VERSION.get(guid) or '8.3.1'
    floor = max(S._vt(declared), S._vt(minimum) if minimum else ())
    return (version(client) or BASE_VERSION) >= floor


def transport_stamp(client):
    return (getattr(client, '_transport_epoch', 0), getattr(client, '_html_response_epoch', 0),
            id(getattr(client, 's', None)), getattr(client, 'sess', None))


def require_origin(S, client, stamp):
    if (S._state.get('client') is not client or transport_stamp(client) != stamp or
            getattr(client, '_interrupted', False) or getattr(client, '_html_response_closing', False)):
        raise _refs.RefError('connection_changed', 'The connection changed during the observation. Find the elements again.')


def witness_original(S,key,handle,ancestors=()):
    for address,value in (*ancestors,(key,handle)):
        previous=F.expected_handle(address)
        if previous and value and previous!=value:
            raise _refs.RefError('ref_unavailable','The original element addresses disagree. Find them again.')
        F.witness_address(address,value)


def retire_python(S,runtime,rows,*,root=None,complete=False,recursive=True):
    wrappers=tuple(e for e in runtime._elements if not e._retired and e._generation==e.client._generation)
    if not wrappers:return
    witnesses=[(e,((e.info['key'],e.info.get('handle')),*e._lineage)) for e in wrappers]
    keys={k for _,pairs in witnesses for k,h in pairs}
    changed=_find_pages.contradiction(rows,keys,root=root,complete=complete,recursive=recursive,
                                     derived=S._DERIVED_REF_SOURCES)
    for e,pairs in witnesses:
        if any(changed(k,h) for k,h in pairs):e._retired=True


@contextmanager
def python_observations(S,runtime):
    if not runtime._elements:
        yield;return
    def received(client,method,key,kind,middle,reply):
        if S._execution.get() is runtime and S._state.get('client') is client:
            frame=_find_pages.native_structure(method,key,kind,middle,reply)
            if frame is not None:
                rows,recursive=frame
                retire_python(S,runtime,rows,root=key,complete=True,recursive=recursive)
    token=tc1c.REPLY_OBSERVERS.set((*tc1c.REPLY_OBSERVERS.get(),received))
    try:yield
    finally:tc1c.REPLY_OBSERVERS.reset(token)


class ReadBudget:
    """Bound starting reads, not receipt of an in-flight native response."""
    def __init__(self, client, seconds=ATTEMPT_SECONDS, count=None):
        self.client = client
        self.end = time.monotonic() + seconds
        self.remaining = count

    def check(self):
        if time.monotonic() >= self.end or self.remaining == 0:
            C.fail('resource_limit', 'The observation read budget was reached. Narrow the request and retry.')

    def sending(self, client):
        if client is not self.client:
            C.fail('connection_changed', 'The observation belongs to another connection.')
        self.check()
        if self.remaining is not None:
            self.remaining -= 1


class Session(C.Session):
    def __init__(self, S, client, action, budget):
        super().__init__(S, client, action, {})
        self.read_budget = budget
        self.scope = tc1c.UI_COMPOSITION.get()

    def check_budget(self):
        self.guard()
        self.read_budget.check()


@contextmanager
def observing(S, client, action, *, budget=None):
    budget = budget or ReadBudget(client)
    session = Session(S, client, action, budget)
    token = tc1c.STRICT_COMPOSITION.set(True)
    guards = tc1c.READ_BUDGETS.get()
    read_token = tc1c.READ_BUDGETS.set(guards if budget.sending in guards else (*guards, budget.sending))
    track = getattr(client, '_track', None)
    client._track = None
    try:
        with (_refs.observation(client) if _refs.observed(client) is None else nullcontext()):
            session.guard()
            reader=Reader(session)
            yield reader
            session.guard()
            handles={k:o.get('handle') for k,o in reader.seen.items()}
            _refs.capture_lineage(client,handles)
            runtime=S._execution.get()
            if runtime is not None:
                for e in tuple(runtime._elements):
                    if not e._retired and e._generation==e.client._generation:
                        ancestors=_refs.ancestor_witnesses(e.info['key'],e.info.get('handle'),handles)
                        if ancestors:e._lineage=ancestors
    finally:
        client._track = track
        tc1c.READ_BUDGETS.reset(read_token)
        tc1c.STRICT_COMPOSITION.reset(token)


def same(a, b):
    if a is None or b is None:
        return a is b
    return O.same(a, b) and all(a.get(k) == b.get(k)
                                for k in ('class', 'type', 'name', 'title', 'form_name'))


def same_window(a, b):
    if not a or not b or not a.get('handle') or a['handle'] != b.get('handle'):
        return a is b and a is None
    if a['key'] == b['key']:
        return a.get('class') == b.get('class')
    return ({a.get('class'), b.get('class')} == {'HomePage', 'MainFrame'} and
            a['key'].partition('[')[2] == b['key'].partition('[')[2])


def signature(rows):
    return {o['key']: tuple(o.get(k) for k in
                ('handle', 'class', 'type', 'name', 'title', 'form_name')) for o in rows}


def failure(exc, **extra):
    if isinstance(exc, C.Failure):
        out = dict(ok=False, code=exc.code, error=str(exc), **exc.details)
    elif isinstance(exc, (N.Failure, _refs.RefError)):
        out = dict(ok=False, code=exc.code, error=str(exc), **getattr(exc, 'details', {}))
    elif isinstance(exc, E.Failure):
        out = dict(exc.result)
    elif isinstance(exc, (tc1c.OperationError, tc1c.UnsettledAction, tc1c.ConnectionFailure)):
        out = exc.result()
    elif isinstance(exc, TimeoutError):
        out = dict(ok=False, code='observation_timeout', error=str(exc))
    else:
        out = dict(ok=False, code=getattr(exc, 'code', 'element_state_unavailable'), error=str(exc))
    return {**out, **extra}


@dataclass
class State:
    value: bool | None
    own: bool | None = None
    reason: str | None = None
    blocker: dict | None = None

    def result(self, prop):
        out = {'ok': self.value is not None, prop: self.value, 'own_' + prop: self.own}
        if self.reason:
            out['reason'] = self.reason
        if self.blocker:
            out['blocker'] = compact(self.blocker)
        if self.value is None:
            out.update(code='element_state_unavailable',
                       error='The effective ' + prop + ' state could not be established.')
        return out


def compact(obj):
    return {k: obj.get(k) for k in ('key', 'handle', 'name')}


class Reader(O.Observation):
    def __init__(self, session):
        super().__init__(session)
        self.root_map = None
        self.active_known = False
        self.active_obj = None
        self.structures = {}
        self.window_trees = {}
        self.direct_forms = {}
        self.seen = {}
        self.uncertain_public = set()
        self.flag_witnesses = {}
        self.page_witnesses = {}
        self.flag_values = {}
        self.page_values = {}
        self.derived = {}
        self.state_values = {}
        # An explicit address and its observed ancestors are immutable for
        # the life of the request, including retries of a strict search.
        self.pins = {}

    def native(self, guid, obj=None, **kwargs):
        self.session.check_budget()
        if not available(self.S, self.c, guid):
            C.fail('unsupported_platform_version', 'A native method required by this observation is unavailable.')
        return super().native(guid, obj, **kwargs)

    def revoke(self, pairs):
        registry = _refs.for_client(self.c)
        for key, handle in pairs.items():
            entry = registry._entries.get(key)
            if entry is not None and entry[1] == handle:
                registry.discard(key)
        runtime = self.S._execution.get()
        if runtime is not None:
            for element in tuple(runtime._elements):
                key = element.info['key']
                if key in pairs and pairs[key] == element.info.get('handle'):
                    element._retired = True

    def pin(self, key, handle=None):
        if handle:
            self.pins.setdefault(key, handle)
        for parent in _find_pages.path(key):
            if parent in self.seen and self.seen[parent].get('handle'):
                self.pins.setdefault(parent, self.seen[parent]['handle'])

    def notice(self, rows, *, root=None, complete=False, recursive=True):
        runtime=self.S._execution.get()
        if runtime is not None:
            retire_python(self.S,runtime,rows,root=root,complete=complete,recursive=recursive)
        _refs.for_client(self.c).observe_structure(rows,root=root,complete=complete,recursive=recursive)
        known = {k: o.get('handle') for k, o in self.seen.items()}
        known.update(self.pins)
        # Derived objects are read from their own native methods; absence
        # from a generic tree is not proof that they have disappeared.
        tree_pairs = {k: h for k, h in known.items()
                      if _find_pages.tree_member(k,root,recursive,self.S._DERIVED_REF_SOURCES)}
        changed = set(_find_pages.conflicts(known, rows))
        changed.update(_find_pages.conflicts(tree_pairs, rows, root=root, complete=complete,
                                             recursive=recursive))
        if changed:
            obsolete = {k: h for k, h in known.items()
                        if any(p in changed for p in _find_pages.path(k))}
            self.revoke(obsolete)
            if any(k in obsolete for k in self.pins):
                C.fail('ref_unavailable', 'The original element or one of its containers changed. Find it again.')

    def remember(self, rows):
        _find_pages.observe(self.c, rows)
        self.notice(rows)
        registry = _refs.for_client(self.c)
        # Temporary discovery must not rebind an old reference or evict
        # unrelated refs, but an actually replaced pair is no longer valid.
        for obj in rows:
            key, handle = obj['key'], obj.get('handle')
            entry = registry._entries.get(key)
            if handle and entry is not None and entry[1] not in (None, handle):
                registry.discard(key)
        for obj in rows:
            key = obj['key']
            old = self.seen.get(key)
            if old is not None and not same(old, obj):
                C.fail('object_state_changed', 'An observed element was rebuilt.', transient=True)
            self.seen[key] = obj
        _refs.remember_observed(self.c, rows, replace=True)
        if self.session.scope is not None:
            for obj in rows:
                self.session.scope.remember(obj)

    def structure(self, key=None, *, recursive=True, public=True):
        # Only discovery is internal here. Never read a protected form's values.
        with E.internal(self.c):
            rows = super().structure(key, recursive=recursive, public=False)
        if not recursive and any(self.S._collection_parent(o['key'])!=key for o in rows):
            C.fail('structure_unavailable','The native one-level collection could not be confirmed.')
        _find_pages.observe(self.c, rows, root=key, complete=True, recursive=recursive)
        self.notice(rows, root=key, complete=True, recursive=recursive)
        for obj in rows:
            if (getattr(self.c, '_service_guard_installed', False) and
                    obj.get('class') == 'ManagedForm' and not obj.get('form_name')):
                self.uncertain_public.add(self.window_key(obj['key']))
        visible = E.filter_objects(self.c, rows)
        if self.session.scope is not None and hasattr(self.session.scope, 'observe_structure'):
            self.session.scope.observe_structure(rows,key,recursive=recursive)
        self.remember(visible)
        return visible if public else rows

    def window_key(self, key):
        while (parent := self.S._collection_parent(key)) is not None:
            key = parent
        return key

    def read_roots(self):
        rows = super().roots(public=False)
        _find_pages.observe(self.c, rows.values(), complete=True, recursive=False)
        self.remember([o for o in rows.values() if not E.protected(self.c, o['key'])])
        return rows

    def roots(self, *, public=False):
        if self.root_map is None:
            self.root_map = self.read_roots()
        return ({k: v for k, v in self.root_map.items() if not E.protected(self.c, k)}
                if public else self.root_map)

    def read_active(self):
        obj = super().active(required=False)
        if obj is not None:
            roots = self.roots()
            known = roots.get(obj['key'])
            if known is None and obj.get('class') == 'HomePage':
                known = roots.get('MainFrame' + obj['key'][len('HomePage'):])
            if not same_window(known, obj):
                C.fail('window_state_changed', 'The active window is not in the confirmed work-window collection.', transient=True)
            self.remember([obj])
        return obj

    def active(self, *, required=True):
        if not self.active_known:
            self.active_obj = self.read_active()
            self.active_known = True
        if required and self.active_obj is None:
            C.fail('active_window_unavailable', 'No addressable work window could be confirmed.', transient=True)
        return self.active_obj

    def root(self, key):
        roots = self.roots()
        obj = roots.get(key)
        if obj is None and key.startswith('HomePage['):
            active = self.active(required=False)
            main = roots.get('MainFrame' + key[len('HomePage'):])
            if active and active['key'] == key and same_window(active, main):
                obj = active
        if not obj or not obj.get('handle'):
            C.fail('ref_unavailable', 'The original window is no longer available.')
        return obj

    def tree(self, key):
        if key not in self.structures:
            self.structures[key] = self.structure(key, public=False)
        return self.structures[key]

    def window_tree(self, key):
        if key not in self.window_trees:
            self.root(key)
            if None in self.structures:
                rows = [o for o in self.structures[None] if self.window_key(o['key']) == key and o['key'] != key]
            else:
                rows = self.tree(key)
            self.window_trees[key] = {o['key']: o for o in rows}
        return self.window_trees[key]

    def public(self, obj):
        key = obj['key']
        if E.protected(self.c, key):
            return False
        if self.window_key(key) in self.uncertain_public:
            return None
        return True

    def lookup(self, key, handle=None):
        self.session.guard()
        if E.protected(self.c, key):
            C.fail('service_form_protected', 'Use the dedicated Testpilot processing actions.')
        try:
            tc1c.validate_address(key, handle)
        except ValueError:
            C.fail('invalid_arguments', 'Use the original address returned by discovery.')
        for address in _find_pages.path(key):
            original=F.expected_handle(address)
            if original:self.pin(address,original)
        self.pin(key, handle)
        root = self.window_key(key)
        if key == root:
            obj = self.root(root)
            # Classify the owner even for a window-addressed inquiry.
            self.window_tree(root)
        else:
            obj = self.window_tree(root).get(key)
            if obj is None:
                parent = self.S._collection_parent(key)
                source = self.S._DERIVED_REF_SOURCES.get(key[len(parent)+1:])
                if source:
                    owner = self.lookup(parent)
                    raw = self.native(source, key=parent, handle=None if source == G.GET_COMMAND_INTERFACE else owner.get('handle'),
                                      middle=self.S.RC)
                    candidate = O.descriptor(raw, source, parent)
                    if candidate and candidate['key'] == key:
                        obj = candidate
                        self.derived[key] = (candidate, owner, source)
                        self.remember([obj])
        if obj is None or not obj.get('handle') or (handle is not None and obj['handle'] != handle):
            if handle:
                self.revoke({key: handle})
            C.fail('ref_unavailable', 'The original element is no longer available. Find it again.')
        if self.public(obj) is not True:
            C.fail('window_identity_unavailable', 'The addressed public element could not be confirmed.')
        self.pin(key, obj['handle'])
        return obj

    def form_for(self, obj):
        key = self.owner(obj['key'])
        if key is None:
            return None
        return self.window_tree(self.window_key(key)).get(key)

    def managed(self, form):
        if form is None or form.get('class') != 'ManagedForm':
            C.fail('unsupported_element_type', 'Address a managed form.')
        self.form_obj = form
        self.window = self.root(self.window_key(form['key']))
        self.nodes = {k: v for k, v in self.window_tree(self.window['key']).items()
                      if k == form['key'] or k.startswith(form['key'] + '.')}
        return form

    def form_activity(self, form):
        window = self.root(self.window_key(form['key']))
        active = self.active(required=False)
        if active is None:
            return None
        if not same_window(window, active):
            return False
        # HomePage/MainFrame can be one logical window, not one interchangeable form.
        if window['key'] != active['key']:
            return None
        key = window['key']
        if key not in self.direct_forms:
            forms = self.read_direct_forms(key)
            recursive_forms = [o for o in self.window_tree(key).values()
                               if self.S._collection_parent(o['key']) == key
                               and o.get('class') in ('ManagedForm', 'UnmanagedForm')]
            if signature(forms) != signature(recursive_forms):
                C.fail('current_form_unavailable', 'The direct and recursive form collections disagree.')
            self.direct_forms[key] = forms
        forms = self.direct_forms[key]
        return True if len(forms) == 1 and same(form, forms[0]) else None

    def read_direct_forms(self, window):
        rows=self.structure(window,recursive=False,public=False)
        return [o for o in rows if o.get('class') in ('ManagedForm','UnmanagedForm')]

    def require_current_form(self, form):
        self.managed(form)
        activity = self.form_activity(form)
        if activity is False:
            C.fail('inactive_form', 'The addressed form is not the current work form.')
        if activity is not True:
            C.fail('current_form_unavailable', 'The currently focused form could not be established.')

    def optional(self, read):
        """Stable property refusal is unknown; transport/identity loss is fatal."""
        try:
            return read()
        except tc1c.OperationError as exc:
            self.session.guard()
            if exc.status not in (8, 9, 10, 11, 12, 13, 17):
                raise
        except C.Failure as exc:
            self.session.guard()
            if exc.code not in ('value_unavailable', 'object_state_unavailable',
                    'check_state_unavailable', 'unsupported_platform_version', 'page_state_unavailable',
                    'cell_value_unavailable'):
                raise
        return None

    def flag_allowed(self, obj, prop):
        cls = obj.get('class')
        if cls == 'ManagedForm':
            return prop in ('enabled', 'readonly') and available(self.S, self.c, O.FLAGS[prop], '8.3.25')
        return cls in N.FLAG_CLASSES[prop] and available(self.S, self.c, O.FLAGS[prop],
                                                        '8.3.4' if cls == 'Button' else None)

    def read_flag(self, obj, prop):
        if not obj.get('handle') or not self.flag_allowed(obj, prop):
            return None
        return self.optional(lambda: self.flag(obj, O.FLAGS[prop]))

    def own_flag(self, obj, prop):
        pair = (obj['key'], prop)
        if pair not in self.flag_values:
            value = self.flag_values[pair] = self.read_flag(obj, prop)
            if value is not None:
                self.flag_witnesses[pair] = (obj, value)
        return self.flag_values[pair]

    def read_page(self, group, nodes):
        def read():
            raw = self.native(G.GET_CURRENT_PAGE, group, middle=self.S.RC)
            item = O.descriptor(raw, G.GET_CURRENT_PAGE, group['key'])
            if not item or self.S._collection_parent(item['key']) != group['key']:
                return None
            actual = nodes.get(item['key'])
            if not O.same(item, actual):
                C.fail('page_state_changed', 'The current page changed during observation.', transient=True)
            return actual if actual.get('type') == 'Page' else None
        return self.optional(read)

    def page_value(self, group, nodes):
        key = group['key']
        if key not in self.page_values:
            value = self.page_values[key] = self.read_page(group, nodes)
            if value is not None:
                self.page_witnesses[key] = (group, nodes, value)
        return self.page_values[key]

    def ancestors(self, obj, form, nodes):
        if obj['key'] == form['key']:
            return [], False
        out = []
        key = self.S._collection_parent(obj['key'])
        unknown = False
        while key and key != form['key']:
            node = nodes.get(key)
            if node is None:
                unknown = True
            else:
                out.append(node)
            key = self.S._collection_parent(key)
        return out, unknown or key is None and obj['key'] != form['key']

    def state(self, obj, prop):
        pair = obj['key'], prop
        if pair not in self.state_values:
            self.state_values[pair] = self._state(obj, prop)
        return self.state_values[pair]

    def _state(self, obj, prop):
        cls = obj.get('class')
        if cls != 'ManagedForm' and cls not in N.FLAG_CLASSES[prop]:
            return State(None, reason='unsupported_element_type')
        form = self.form_for(obj)
        if form is None:
            return State(None, reason='form_state_unavailable')
        nodes = self.window_tree(self.window_key(obj['key']))
        own = self.own_flag(obj, prop)
        ancestors, unknown = self.ancestors(obj, form, nodes)
        unknown_reason = 'ancestor_state_unavailable' if unknown else None
        visible = None
        if prop == 'visible':
            activity = self.form_activity(form)
            if activity is False:
                return State(False, own, 'inactive_window', self.root(self.window_key(obj['key'])))
            if activity is None:
                unknown_reason = 'form_state_unavailable'
            if cls == 'ManagedForm':
                return State(activity, own, 'form_state_unavailable' if activity is None else None)
            for node in [obj, *ancestors]:
                if node.get('class') == 'Group' and node.get('type') is None:
                    unknown_reason = 'page_state_unavailable'
                if node.get('type') == 'Page':
                    group = nodes.get(self.S._collection_parent(node['key']))
                    current = self.page_value(group, nodes) if group and group.get('type') == 'Pages' else None
                    if current is None:
                        unknown_reason = 'page_state_unavailable'
                    elif not O.same(current, node):
                        return State(False, own, 'inactive_page', node)
        if prop == 'enabled':
            visible = self.state(obj, 'visible')
            if visible.value is False:
                return State(False, own, visible.reason, visible.blocker)
            if visible.value is None:
                unknown_reason = visible.reason

        blocked = prop == 'readonly'
        reason = {'visible': 'hidden_parent', 'enabled': 'disabled_parent', 'readonly': 'readonly_parent'}[prop]
        for node in ancestors:
            # Button ancestors do not have a read-only property; they are not
            # a universal inheritance mechanism. Unknown containers are unknown.
            if prop == 'readonly' and node.get('class') == 'Button':
                continue
            if prop in ('enabled', 'readonly'):
                from _report_settings_layout import service_ancestor
                if service_ancestor(obj, node, form, nodes):
                    continue
            value = self.own_flag(node, prop)
            if value is blocked:
                return State(blocked, own, reason, node)
            if value is None:
                unknown_reason = unknown_reason or 'ancestor_state_unavailable'
        if prop == 'enabled' and cls != 'ManagedForm':
            value = self.own_flag(form, prop)
            if value is False:
                return State(False, own, 'disabled_form', form)
            if value is None:
                unknown_reason = unknown_reason or 'form_state_unavailable'
        if own is blocked:
            return State(blocked, own, {'visible': 'own_visible_false', 'enabled': 'own_enabled_false',
                                        'readonly': 'own_readonly_true'}[prop])
        if prop == 'readonly' and cls != 'ManagedForm':
            value = self.own_flag(form, prop)
            if value is not False:
                unknown_reason = ('form_readonly_scope_unavailable' if value is True
                                  else unknown_reason or 'form_state_unavailable')
        if own is None:
            unknown_reason = unknown_reason or ('form_state_unavailable' if cls == 'ManagedForm' else 'own_state_unavailable')
        return State(None, own, unknown_reason) if unknown_reason else State(not blocked, own)

    def effective(self, obj, prop):
        state = self.state(obj, prop)
        if state.value is None:
            C.fail('element_state_unavailable', 'The effective state is unknown.', reason=state.reason)
        return state.value

    def verify_form(self, objects=(), *, flags=False, dynamic=()):
        # The current-row reader uses this hook between two value vectors.
        # Unlike its legacy adapter, we also require the actual focused form.
        self.verify()
        if self.form_obj is None or self.form_activity(self.form_obj) is not True:
            C.fail('current_form_unavailable', 'The current work form could not be established.')

    def verify(self, *, structures=True, ordered=False):
        # Only successful property witnesses justify definite results.
        for (_, prop), (obj, old) in self.flag_witnesses.items():
            if self.read_flag(obj, prop) is not old:
                C.fail('element_state_changed', 'An observed property changed during reading.', transient=True)
        for group, nodes, old in self.page_witnesses.values():
            if not O.same(self.read_page(group, nodes), old):
                C.fail('page_state_changed', 'The current page changed during reading.', transient=True)
        if structures:
            for key, rows in self.structures.items():
                if structures is not True and key not in structures:
                    continue
                fresh = self.structure(key, public=False)
                if (signature(fresh) != signature(rows)
                        or ordered and [o['key'] for o in fresh] != [o['key'] for o in rows]):
                    C.fail('object_state_changed', 'The observed structure changed during reading.', transient=True)
            for key, (obj, owner, source) in self.derived.items():
                raw = self.native(source, key=owner['key'],
                                  handle=None if source == G.GET_COMMAND_INTERFACE else owner.get('handle'),
                                  middle=self.S.RC)
                if not same(obj, O.descriptor(raw, source, owner['key'])):
                    C.fail('ref_unavailable', 'The derived object changed during reading.')
        if self.root_map is not None:
            fresh = self.read_roots()
            if signature(fresh.values()) != signature(self.root_map.values()):
                C.fail('window_state_changed', 'The work-window collection changed.', transient=True)
            if ordered:
                previous = [(key, obj.get('home_page'), obj.get('is_main')) for key, obj in self.root_map.items()]
                current = [(key, obj.get('home_page'), obj.get('is_main')) for key, obj in fresh.items()]
                if current != previous:
                    C.fail('window_state_changed', 'The ordered work-window collection changed.', transient=True)
        for key, forms in self.direct_forms.items():
            if signature(self.read_direct_forms(key)) != signature(forms):
                C.fail('object_state_changed', 'The direct form collection changed during reading.', transient=True)
        if self.active_known and not same(self.active_obj, self.read_active()):
            C.fail('window_state_changed', 'The active work window changed.', transient=True)
        self.session.guard()


def read_state(S, client, key, handle, prop):
    try:
        with observing(S, client, 'is_' + prop) as reader:
            target = reader.lookup(key, handle)
            state = reader.state(target, prop)
            reader.verify()
            result = state.result(prop)
            if state.reason == 'unsupported_element_type':
                result.update(code='unsupported_element_type', error='This element does not expose the requested property.')
            return result
    except (C.Failure, N.Failure, E.Failure, _refs.RefError, tc1c.OperationError,
            OSError, RuntimeError, ValueError) as exc:
        return failure(exc, **{prop: None, 'own_' + prop: None})


def read_fields(S, client, entries, properties):
    from _field_batches import bounded, property_error, read_property, _extra_fields, error, Failure
    import _form_details as D
    invalid = property_error(properties)
    if invalid is not None:
        return dict(invalid, results=[])
    props = tuple(properties or ('text',))
    try:
        entries = bounded(entries, ('key', 'handle'))
        if any(not entry.get('handle') for entry in entries):
            raise Failure('ref_unavailable','Find each field again; its original handle is required.')
        keys = [entry['key'] for entry in entries]
        if len(set(keys)) != len(keys):
            raise Failure('duplicate_target', 'Each element may appear only once.')
        with observing(S, client, 'read_fields') as reader:
            objects = [reader.lookup(entry['key'], entry['handle']) for entry in entries]
            if any(obj.get('class') != 'EditField' for obj in objects):
                raise Failure('unsupported_element_type', 'This action requires form fields.')
            owners = {reader.owner(obj['key']) for obj in objects}
            if len(owners) != 1 or None in owners:
                raise Failure('form_mismatch', 'All fields must belong to one managed form.')
            form = reader.form_for(objects[0])
            reader.require_current_form(form)
            results, reasons = [], []
            for index, obj in enumerate(objects):
                item = dict(index=index, name=obj.get('name'), status='read', values={})
                results.append(item)
                for prop in props:
                    reader.session.check_budget()
                    if prop in FLAGS:
                        state = reader.state(obj, prop)
                        item['values'][prop] = state.value
                        item['values']['own_' + prop] = state.own
                        if state.reason:
                            b = state.blocker or {}
                            reasons.append(dict(index=index, property=prop, reason=state.reason,
                                blocker_key=b.get('key'), blocker_handle=b.get('handle'), blocker_name=b.get('name')))
                        if state.value is None:
                            item['status'] = 'partial'
                            item.setdefault('unavailable', {})[prop] = dict(
                                code='element_state_unavailable', error='The effective state could not be established.',
                                reason=state.reason)
                    elif prop not in D.FIELD_PROPERTIES:
                        try:
                            item['values'][prop] = read_property(S, client, obj, prop)
                        except (Failure, tc1c.OperationError) as exc:
                            reader.session.guard()
                            item['values'][prop] = None
                            item['status'] = 'partial'
                            item.setdefault('unavailable', {})[prop] = error(exc)
            out = dict(ok=False, results=results)
            extra = tuple(prop for prop in props if prop in D.FIELD_PROPERTIES)
            if extra:
                cause = _extra_fields(S, client, form['key'], reader.window['key'], objects, results, extra)
                if cause:
                    out.update(cause)
            reader.verify()
            order = [k for prop in D.selected_properties(props) for k in
                     ((prop, 'own_' + prop) if prop in FLAGS else (prop,))]
            for item in results:
                item['values'] = {k: item['values'][k] for k in order if k in item['values']}
            out['ok'] = all(item['status'] == 'read' for item in results)
            if reasons:
                out['state_reasons'] = reasons
            return out
    except Failure as exc:
        return dict(ok=False, results=[], **error(exc))
    except (C.Failure, N.Failure, E.Failure, _refs.RefError, tc1c.OperationError,
            OSError, RuntimeError, ValueError) as exc:
        return failure(exc, results=[])
