"""Bounded, connection-owned UI references. No UI data or scenario contents live here."""
from collections import OrderedDict
from contextlib import contextmanager
from contextvars import ContextVar
import os
import uuid


def _limit():
    try:
        value = int(os.environ.get('TC1C_REF_LIMIT', '100000'))
        if value > 0:
            return value
    except ValueError:
        pass
    raise ValueError('TC1C_REF_LIMIT must be a positive integer')


LIMIT = _limit()
_OBSERVATION = ContextVar('form_observation_addresses', default=None)
_LINEAGE = ContextVar('issued_observation_lineage', default=None)
_PYTHON_LINEAGE = ContextVar('python_element_lineage', default=None)


@contextmanager
def lineage_capture(client):
    token=_LINEAGE.set((client,{}))
    try:yield
    finally:_LINEAGE.reset(token)


@contextmanager
def python_lineage_capture():
    evidence={}
    token=_PYTHON_LINEAGE.set(evidence)
    try:yield evidence
    finally:_PYTHON_LINEAGE.reset(token)


def capture_lineage(client, handles):
    # Share the actual ancestor strings/pairs among all refs from this frame.
    evidence={k:(k,h) for k,h in handles.items() if h is not None}
    state=_LINEAGE.get()
    if state is not None and state[0] is client:
        state[1].clear();state[1].update(evidence)
    python=_PYTHON_LINEAGE.get()
    if python is not None:
        python.clear();python.update(evidence)


def ancestor_witnesses(key,handle,observed):
    from _find_pages import path
    def pair(k):
        value=observed.get(k)
        return value if isinstance(value,tuple) else (k,value)
    if handle is None or pair(key)[1]!=handle:return ()
    return tuple(p for k in path(key)[:-1] if (p:=pair(k))[1] is not None)


@contextmanager
def observation(client):
    """Internal discovery must not evict refs issued to the caller."""
    token = _OBSERVATION.set((client, {}))
    try:
        yield
    finally:
        _OBSERVATION.reset(token)


def observed(client):
    state = _OBSERVATION.get()
    return state[1] if state is not None and state[0] is client else None


def remember_observed(client, objects, *, replace=False):
    nodes = observed(client)
    if nodes is None:
        return False
    for obj in objects:
        key = obj.get('key')
        if key and (replace or key not in nodes):
            nodes[key] = obj
    return True


def observed_handle(key, registry):
    state = _OBSERVATION.get()
    if state is not None and key in state[1]:
        return state[1][key].get('handle')
    return registry.get(key)


class RefError(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class Registry:
    def __init__(self, limit=LIMIT, *, prefix='e'):
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError('reference limit must be a positive integer')
        self.limit = limit
        self._entries = OrderedDict()  # key -> (ref, handle), also replaces the handle cache
        self._keys = {}                # ref -> same key string
        self._lineage = {}             # Only ancestors of currently issued strict references.
        self._field_types = {}
        self._namespace = uuid.uuid4().hex[:12]
        self._prefix = prefix
        self._counter = 0

    def __len__(self):
        return len(self._entries)

    def get(self, key, default=None):
        entry = self._entries.get(key)
        if entry is None:
            return default
        self._entries.move_to_end(key)
        return entry[1]

    def __setitem__(self, key, handle):
        self.remember(key, handle)

    def discard(self, key):
        self._lineage.pop(key,None)
        self._field_types.pop(key, None)
        entry = self._entries.pop(key, None)
        if entry:
            del self._keys[entry[0]]

    def observe_native(self, method, root, kind, middle, reply):
        """Forget proved obsolete references; do not publish or fill the LRU."""
        from guids import GET_CHILD_OBJECTS
        if method!=GET_CHILD_OBJECTS or kind!='read':return
        history = getattr(self, '_action_history', None)
        if not self._entries and (history is None or not history.relevant(root)):
            return
        from _find_pages import native_structure
        # This is only local work on a native frame already received. For a
        # nested receiver, unrelated windows cannot prove a disappearance.
        if (root is not None and not any(k.startswith(root+'.') for k in self._entries)
                and (history is None or not history.relevant(root))):
            return
        frame=native_structure(method,root,kind,middle,reply)
        if frame is None:return
        rows,recursive=frame
        self.observe_structure(rows,root=root,complete=True,recursive=recursive)

    def observe_structure(self,rows,*,root=None,complete=False,recursive=True):
        from _find_pages import contradiction
        history = getattr(self, '_action_history', None)
        if history is not None:
            history.observe_structure(rows, root=root, complete=complete, recursive=recursive)
        relevant={k:v[1] for k,v in self._entries.items() if root is None or k.startswith(root+'.')}
        if not relevant:return
        witnesses={}
        for key,handle in relevant.items():
            # Cached ancestor refs may come from a different observation than
            # this leaf (e.g. a newly focused control). Only simultaneously
            # observed ancestry is evidence of the issued leaf's identity.
            ancestors=self._lineage.get(key,())
            witnesses[key]=((key,handle),*ancestors)
        keys={k for pairs in witnesses.values() for k,h in pairs}
        changed=contradiction(rows,keys,root=root,complete=complete,recursive=recursive,
                              derived=('CI','CommandPanel','ContextMenu','MoxelEditField'))
        for key,pairs in witnesses.items():
            if any(changed(k,h) for k,h in pairs):self.discard(key)
        for obj in rows:
            self.note_type(obj)

    def note_type(self, obj):
        key, handle = obj.get('key'), obj.get('handle')
        entry = self._entries.get(key)
        if obj.get('class') == 'EditField' and handle and entry is not None and entry[1] == handle and obj.get('type'):
            self._field_types[key] = obj['type']

    def field_type(self, key, handle):
        entry = self._entries.get(key)
        return self._field_types.get(key) if entry is not None and entry[1] == handle else None

    def witness(self,key,handle,observed):
        ancestors=ancestor_witnesses(key,handle,observed)
        if ancestors:self._lineage[key]=ancestors

    def capture_witness(self,key,handle):
        capture=_LINEAGE.get()
        if capture is not None and vars(capture[0]).get('_object_handles') is self:
            self.witness(key,handle,capture[1])

    def remember(self, key, handle=None):
        entry = self._entries.get(key)
        if entry and (handle is None or entry[1] is None or entry[1] == handle):
            self._entries[key] = (entry[0], handle if handle is not None else entry[1])
            self._entries.move_to_end(key)
            self.capture_witness(key,self._entries[key][1])
            return entry[0]
        self.discard(key)
        while len(self) >= self.limit:
            self.discard(next(iter(self._entries)))
        self._counter += 1
        ref = self._prefix + self._namespace + '-' + format(self._counter, 'x')
        self._entries[key] = (ref, handle)
        self._keys[ref] = key
        self.capture_witness(key,handle)
        return ref

    def publish(self, pairs):
        """Keep EVERY reference in one response valid, or fail before changing the registry."""
        if len(pairs) > self.limit:
            raise RefError('ref_limit_exceeded',
                           'Too many elements for one response. Narrow the search by name, class or root_ref, '
                           'or increase TC1C_REF_LIMIT.')
        # Evict only entries outside this response, including when existing entries are LRU.
        for key in pairs:
            if key in self._entries:
                self._entries.move_to_end(key)
        excess = len(self) + sum(k not in self._entries for k in pairs) - self.limit
        while excess > 0:
            key = next(iter(self._entries))
            self.discard(key)
            excess -= 1
        return {key: self.remember(key, handle) for key, handle in pairs.items()}

    def resolve(self, ref):
        key = self._keys.get(ref)
        if key is None:
            raise RefError('stale_ref', 'Unknown or expired element reference. Find the element again.')
        self._entries.move_to_end(key)
        return key, self._entries[key][1]


def for_client(client):
    if client is None:
        raise RefError('not_connected', 'Connect to the test client, then find the element again.')
    registry = getattr(client, '_object_handles', None)
    epoch = getattr(client, '_transport_epoch', None)
    if isinstance(registry,Registry) and getattr(registry,'_transport_epoch',epoch)!=epoch:
        registry = None
    if not isinstance(registry, Registry):
        previous = registry or {}
        registry = Registry()
        for key, handle in previous.items():
            registry.remember(key, handle)
        client._object_handles = registry
    registry._transport_epoch = epoch
    return registry


# Only these response slots contain UI objects. Never rewrite table values, document
# cells, text, HTML, attachments, criteria or recorded scenarios, even if they look like keys.
OBJECT_SLOTS = {
    'choose_from_drop_list': 'window', 'execute_choice_from_choice_list': 'window',
    'click': 'window', 'click_html_element': 'window', 'set_html_value': 'window',
    'execute_choice_from_menu': 'window',
    'list_html_pages': 'pages', 'wait_html_page': 'page', 'get_child_objects': 'children', 'find_objects': 'objects', 'find_object': 'object',
    'wait_for_object_displayed': 'object',
    'get_context_menu': 'menu', 'get_parent': 'parent', 'get_command_bar': 'commandbar',
    'get_command_interface': 'commands', 'get_current_page': 'page',
    'find_default_button': 'button', 'get_current_item': 'item', 'get_current_element': 'item',
    'get_linked_window': 'window', 'get_current_area_field': 'field',
    'get_element_actions': 'element',
    'start_choosing': 'window', 'execute_command': 'window',
    'set_cell_text': 'current_item',
    'set_row_values': 'page',
}


_CONTEXT_LISTS = ('elements', 'tables', 'documents', 'pages', 'errors', 'table_rows')
_CONTEXT_RELATIONS = ('parent_key', 'current_column_key', 'current_page_key', 'field_key')


def context_pairs(payload, registry):
    """Only declared context addresses; field values and choice text are never addresses."""
    import _collection
    nodes = [payload.get('form'), payload.get('input'), payload.get('root')]
    nodes.extend(v for field in _CONTEXT_LISTS for v in payload.get(field, []))
    pairs = {v['key']: v.get('handle') or observed_handle(v['key'], registry) for v in nodes
             if isinstance(v, dict) and _collection.is_object_key(v.get('key'))}
    for obj in [payload, *nodes, *payload.get('choices', [])]:
        if not isinstance(obj, dict):
            continue
        for field in ('current_key', *_CONTEXT_RELATIONS):
            key = obj.get(field)
            if _collection.is_object_key(key) and key not in pairs:
                pairs[key] = observed_handle(key, registry)
    return pairs


def _published_reference(registry, refs, key, handle=None):
    # A compound receipt has its own pair-keyed projection. A historical
    # occurrence must not acquire the reference of a replacement instance.
    return registry.reference(key,handle) if hasattr(registry,'reference') else refs.get(key)


def _reference_reason(registry, obj, key, handle=None):
    if obj.get('ref') is None and hasattr(registry,'reason'):
        obj.update(reference_status='unavailable',reference_reason=registry.reason(key,handle))
    return obj


def _present_context(payload, registry):
    refs = registry.publish(context_pairs(payload, registry))
    def node(obj):
        if not isinstance(obj, dict):
            return obj
        out = {}
        for field, value in obj.items():
            if field == 'handle':
                continue
            if field == 'key' or field in ('current_key', *_CONTEXT_RELATIONS):
                name = 'ref' if field == 'key' else field[:-3] + 'ref'
                handle=obj.get('handle' if field=='key' else field[:-3]+'handle')
                out[name] = _published_reference(registry,refs,value,handle) if value is not None else None
                if field=='key' and value is not None:
                    _reference_reason(registry,out,value,handle)
            else:
                out[field] = value
        return out
    out = dict(payload)
    if 'current_key' in out:
        out['current_ref'] = _published_reference(registry,refs,out.pop('current_key'),out.get('current_handle'))
    for field in ('form', 'input', 'root'):
        if field in out:
            out[field] = node(out[field])
    for field in (*_CONTEXT_LISTS, 'choices'):
        if field in out:
            out[field] = [node(v) for v in out[field]]
    if 'removed' in out:
        # These describe the previous state. Never publish a live ref for a removed object.
        out['removed'] = [{k: v for k, v in obj.items() if k not in ('key', 'handle')}
                          for obj in out['removed']]
    return out


def _failure_objects(context):
    nodes = [context.get('target'), context.get('focused_element'), context.get('table'), context.get('window')]
    nodes.extend(context.get('ancestors', []))
    table = context.get('table')
    if isinstance(table, dict):
        nodes.append(table.get('current_column'))
    unique = {}
    for obj in nodes:
        if isinstance(obj, dict) and obj.get('key'):
            unique[id(obj)] = obj
    return list(unique.values())


def _envelopes(payload, action):
    """Declared result containers only; never inspect arbitrary cell text or UI values."""
    yield payload
    if action in ('set_fields', 'set_row_values', 'add_rows'):
        for row in payload.get('results', []):
            if isinstance(row, dict):
                yield row
                if action == 'add_rows' and isinstance(row.get('fill'), dict):
                    yield from _envelopes(row['fill'], 'set_row_values')


def historical_action_receipt(payload):
    witness = payload.get('unsettled_native_action') if isinstance(payload,dict) else None
    if not isinstance(witness,dict):
        return payload
    receipt = {key:value for key,value in witness.items() if key not in ('key','handle')}
    receipt.update(reference_status='unavailable',reference_reason='unverified')
    return dict(payload,unsettled_native_action=receipt)


def _selection_envelopes(payload):
    """Known result edges, not dictionaries containing application values."""
    yield payload
    for name in ('selection', 'fill', 'cause'):
        value = payload.get(name)
        if isinstance(value, dict):
            yield from _selection_envelopes(value)
    for row in payload.get('results', []):
        if isinstance(row, dict):
            yield from _selection_envelopes(row)


def _selection_present(payload, registry):
    import copy
    import _collection
    out = copy.deepcopy(payload)
    envelopes = list(_selection_envelopes(out))
    pairs = {}

    def add(obj):
        if isinstance(obj, dict) and _collection.is_object_key(obj.get('key')):
            key = obj['key']
            pairs.setdefault(key, obj.get('handle') or registry.get(key))

    # A resume requires the original field, not the enclosing table or modal.
    for item in envelopes:
        if item.get('dialog_open') is True or item.get('creation_opened') is True:
            add(item.get('source'))
    for item in envelopes:
        target = item.get('target')
        if _collection.is_object_key(target):
            pairs.setdefault(target, registry.get(target))
        for name in ('source', 'window', 'page'):
            add(item.get(name))
        for obj in _failure_objects(item.get('failure_context', {})):
            add(obj)
    refs = registry.publish(dict(list(pairs.items())[:registry.limit]))

    def convert(obj):
        key = obj.get('key')
        if not _collection.is_object_key(key):
            if 'key' in obj and key is None:
                obj.pop('key')
                obj.pop('handle', None)
                obj['ref'] = None
            return
        obj.pop('key')
        handle=obj.pop('handle', None)
        obj['ref'] = _published_reference(registry,refs,key,handle)
        _reference_reason(registry,obj,key,handle)
        if obj['ref'] is None:
            obj['reference_status'] = 'unavailable'

    for item in envelopes:
        target = item.get('target')
        if _collection.is_object_key(target):
            item['target'] = _published_reference(registry,refs,target)
            if item['target'] is None:
                item['reference_status'] = 'unavailable'
        for name in ('source', 'window', 'page'):
            if isinstance(item.get(name), dict):
                convert(item[name])
        for obj in _failure_objects(item.get('failure_context', {})):
            convert(obj)
    return out


def present(payload, action, registry, *, original_target=None):
    out = _present_base(payload, action, registry, original_target=original_target)
    if not isinstance(out, dict):
        return out

    def reference(key, handle):
        if not key or not handle:
            return None
        if hasattr(registry, 'reference'):  # Sequence projection, verified at delivery.
            return registry.optional_reference(key, handle) if hasattr(registry, 'optional_reference') else registry.reference(key, handle)
        entry = registry._entries.get(key)
        if entry is not None:
            return entry[0] if entry[1] == handle else None
        if len(registry) >= registry.limit:
            return None
        return registry.publish({key: handle})[key]

    def node(obj):
        if not isinstance(obj, dict) or 'key' not in obj:
            return obj
        value = dict(obj)
        key, handle = value.pop('key', None), value.pop('handle', None)
        value['ref'] = reference(key, handle)
        if value['ref'] is None:
            value['reference_status'] = 'unavailable'
        return value

    def blocker(row):
        if 'blocker_key' not in row:
            return row
        value = dict(row)
        key, handle = value.pop('blocker_key', None), value.pop('blocker_handle', None)
        value['blocker_ref'] = reference(key, handle)
        return value

    if action in ('get_report_settings','set_report_settings'):
        for slot in ('form','window'):
            if isinstance(out.get(slot),dict):out[slot]=node(out[slot])
        if action=='get_report_settings':
            rows=[]
            for original in out.get('settings',[]):
                row=node(original);details=dict(row.get('details') or {})
                for role in ('use','value','comparison','period_start','period_end','period_button'):
                    if isinstance(details.get(role),dict):details[role]=node(details[role])
                row['details']=details;rows.append(row)
            out['settings']=rows
        if isinstance(out.get('candidates'),list):out['candidates']=[node(row) for row in out['candidates']]

    if action in ('find_object', 'find_objects'):
        for slot in ('suggestions', 'candidates'):
            if slot in out:
                items = [blocker(node(row)) for row in out[slot]]
                names = list(dict.fromkeys(k for row in items for k in row))
                out[slot] = [{k: row.get(k) for k in names} for row in items]
    if action in ('read_rows','find_rows','search','search_advanced','clear_list_search','get_list_search_state'):
        for slot in ('column_details','column_groups','sources','candidates'):
            if isinstance(out.get(slot),list):
                items = []
                for original in out[slot]:
                    row=node(original)
                    if 'ref' in row and row['ref'] is None:
                        row['reference_reason'] = (registry.reason(original.get('key'),original.get('handle'))
                            if hasattr(registry,'reason') else 'ref_limit_exceeded' if len(registry)>=registry.limit else 'closed_or_stale')
                    items.append(row)
                names = list(dict.fromkeys(k for row in items for k in row))
                out[slot] = [{k:row.get(k) for k in names} for row in items]
    if action in ('is_visible', 'is_enabled', 'is_readonly', 'set_check', 'select_rows',
                  'execute_choice_from_menu', 'set_list_settings', 'clear_list_search',
                  'expand', 'collapse', 'delete_view_status_item') and 'blocker' in out:
        out['blocker'] = node(out['blocker'])
    if action in ('set_check','select_rows','execute_choice_from_menu','set_list_settings',
                  'clear_list_search','expand','collapse','delete_view_status_item'):
        out=historical_action_receipt(out)
    if action=='run_scenario':
        if isinstance(out.get('steps'),list):
            out['steps']=[historical_action_receipt(step) for step in out['steps']]
        if 'last_failed_step' in out:
            out['last_failed_step']=historical_action_receipt(out['last_failed_step'])
    if action == 'read_fields' and 'state_reasons' in out:
        out['state_reasons'] = [blocker(row) for row in out['state_reasons']]
    if action == 'get_current_element' and isinstance(out.get('details'), dict):
        detail = dict(out['details'])
        for slot in ('table', 'current_column'):
            if slot in detail:
                detail[slot] = node(detail[slot])
        out['details'] = detail
    for envelope in _envelopes(out, action):
        if (isinstance(envelope.get('failure_context'), dict) and
                isinstance(envelope['failure_context'].get('element_state'), dict)):
            context = dict(envelope['failure_context'])
            state = dict(context['element_state'])
            if 'blocker' in state:
                state['blocker'] = node(state['blocker'])
            context['element_state'] = state
            envelope['failure_context'] = context
    return out


def _present_base(payload, action, registry, *, original_target=None):
    if (isinstance(payload, dict) and action in ('select_value', 'select_values', 'get_value_types', 'set_fields', 'set_row_values', 'add_rows')
            and any(isinstance(v.get('source'), dict) or isinstance(v.get('window'), dict)
                    for v in _selection_envelopes(payload))):
        return _selection_present(payload, registry)
    import _collection
    if not isinstance(payload, dict):
        return payload
    if action == 'output_list':
        # A returned document takes precedence over the old table and the
        # optional window diagnostic, including with a one-entry registry.
        out = dict(payload)
        pairs = {}
        for slot in ('document', 'dialog', 'window'):
            obj = out.get(slot)
            if isinstance(obj, dict) and _collection.is_object_key(obj.get('key')):
                if obj['key'] in pairs or len(pairs) < registry.limit:
                    pairs[obj['key']] = obj.get('handle')
        target = out.pop('target', None)
        if _collection.is_object_key(target) and (target in pairs or len(pairs) < registry.limit):
            pairs.setdefault(target, registry.get(target))
        refs = registry.publish(pairs)
        for slot in ('document', 'dialog', 'window'):
            obj = out.get(slot)
            if isinstance(obj, dict) and _collection.is_object_key(obj.get('key')):
                obj = dict(obj)
                key = obj.pop('key')
                handle=obj.pop('handle', None)
                obj['ref'] = _published_reference(registry,refs,key,handle)
                _reference_reason(registry,obj,key,handle)
                if obj['ref'] is None:
                    obj['reference_status'] = 'unavailable'
                out[slot] = obj
        if target in refs:
            out['target'] = _published_reference(registry,refs,target)
        return out
    if action in ('get_list_settings', 'get_list_settings_fields', 'set_list_settings', 'reset_list_settings',
                  'get_list_search_fields', 'search_advanced', 'clear_list_search') and 'child' in payload:
        # The source reference has priority over optional diagnostics. Never
        # reinterpret parameters or field values as element addresses.
        import copy
        out = copy.deepcopy(payload)
        child = out.pop('child')
        target = out.get('target')
        valid_target=_collection.is_object_key(target) and target in registry._entries
        if original_target is not None:
            valid_target=(valid_target and target==original_target[0] and bool(original_target[1])
                          and registry._entries[target][1]==original_target[1])
        pairs = {target: registry.get(target)} if valid_target else {}
        key = child.get('key') if isinstance(child, dict) else None
        if _collection.is_object_key(key) and child.get('handle') and (key in pairs or len(pairs) < registry.limit):
            pairs[key] = child['handle']
        diagnostics = [obj for envelope in _selection_envelopes(out)
                       for obj in _failure_objects(envelope.get('failure_context', {}))]
        for obj in diagnostics:
            address = obj['key']
            if _collection.is_object_key(address) and (address in pairs or len(pairs) < registry.limit):
                pairs.setdefault(address, obj.get('handle') or registry.get(address))
        refs = registry.publish(pairs)
        if _collection.is_object_key(target):
            out['target'] = _published_reference(registry,refs,target) if valid_target or original_target is None else None
            if original_target is not None and not valid_target:
                out.update(reference_status='unavailable',reference_reason='closed_or_stale')
        out['child_ref'] = _published_reference(registry,refs,key,child.get('handle') if isinstance(child,dict) else None)
        if out['child_ref'] is None:
            out.update(reference_status='unavailable', suggested_action='get_active_window')
        for obj in {id(o):o for o in diagnostics}.values():
            address = obj.pop('key')
            handle=obj.pop('handle', None)
            obj['ref'] = _published_reference(registry,refs,address,handle)
            _reference_reason(registry,obj,address,handle)
            if obj['ref'] is None:
                obj['reference_status'] = 'unavailable'
        return out
    if action in ('read_snapshot', 'compare_snapshots'):
        return payload
    if action == 'get_context':
        return _present_context(payload, registry)
    pairs = {}
    objects = []
    slot = OBJECT_SLOTS.get(action)
    value = payload.get(slot) if slot else None
    if isinstance(value, list):
        objects = [v for v in value if isinstance(v, dict) and _collection.is_object_key(v.get('key'))]
    elif isinstance(value, dict) and _collection.is_object_key(value.get('key')):
        objects = [value]
    if action == 'set_row_values' and isinstance(value, dict):
        # The page is failure diagnostics; the table target takes priority.
        objects = []
    snapshot_slots = ('changes', 'observed', 'added', 'errors', 'tables', 'table_changes',
                      'unobserved', 'interaction_changes') if action in ('create_snapshot', 'compare_snapshot') else ()
    for field in snapshot_slots:
        objects.extend(v for v in payload.get(field, []) if isinstance(v, dict)
                       and _collection.is_object_key(v.get('key')))
    if action == 'get_active_window' and _collection.is_object_key(payload.get('key')):
        objects.append(payload)
    for obj in objects:
        pairs[obj['key']] = obj.get('handle') or registry.get(obj['key'])
    interaction_relations = {}
    if action == 'compare_snapshot':
        for item in payload.get('interaction_changes', []):
            relations = {}
            for field in ('current_key', *_CONTEXT_RELATIONS):
                key = item.get(field)
                handle = item.get(field[:-3] + 'handle')
                if _collection.is_object_key(key) and handle:
                    pairs[key] = handle
                    relations[field] = key
            interaction_relations[id(item)] = relations
    envelopes = list(_envelopes(payload, action))
    extra_pages = [v['page'] for v in envelopes if isinstance(v.get('page'), dict) and v['page'].get('key')]
    # Address echoes at the top level have defined semantics, unlike arbitrary UI data.
    echoes = {}
    historical_target=False
    echo_fields = ['target', 'parent', 'window']
    if action == 'table_add_row':
        echo_fields.append('table')
    if action == 'close_window' and not payload.get('native'):
        echo_fields.append('closed')
    for field in echo_fields:
        key = payload.get(field)
        if _collection.is_object_key(key):
            if field=='target' and original_target is not None:
                original_key,original_handle=original_target
                entry=registry._entries.get(key)
                if key!=original_key or not original_handle or entry is None or entry[1]!=original_handle:
                    historical_target=True
                    continue
            pairs.setdefault(key, registry.get(key))
            echoes[field] = key
    suggestion = payload.get('suggested_call') if action in ('set_cell_text', 'get_cell_text') else None
    args = suggestion.get('arguments') if isinstance(suggestion, dict) else None
    argument_targets = {}
    if isinstance(args, dict):
        for field in ('key', 'root_key'):
            key = args.get(field)
            if _collection.is_object_key(key):
                pairs.setdefault(key, args.get('handle') or registry.get(key))
                argument_targets[field] = key
    missing_cell_refs = set()
    if action == 'set_cell_text' and len(pairs) > registry.limit:
        # The edit has already happened. Keep its result and target even when
        # the current editor or a suggested call cannot receive another reference.
        optional = dict.fromkeys([o['key'] for o in objects] + list(argument_targets.values()))
        for key in reversed(optional):
            if len(pairs) <= registry.limit:
                break
            if key not in echoes.values():
                pairs.pop(key, None)
                missing_cell_refs.add(key)
    if action in ('click', 'start_choosing', 'execute_command', 'choose_from_drop_list',
                  'execute_choice_from_choice_list','execute_choice_from_menu') and len(pairs) > registry.limit and isinstance(value, dict):
        # The action has already happened. Losing an optional window ref must not
        # turn its response into a failed action that the caller might repeat.
        window_key = value.get('key')
        if window_key not in echoes.values():
            pairs.pop(window_key, None)
            value = {**value, 'key': None, 'reference_status': 'unavailable',
                     'code': 'ref_limit_exceeded',
                     'message': 'The window reference exceeds TC1C_REF_LIMIT. Find the window separately.'}
    if action in ('click_html_element', 'set_html_value') and isinstance(value, dict):
        key = value.get('key')
        if key in pairs and key not in registry._entries and len(registry) >= registry.limit:
            # HTML diagnostics are optional; do not evict the field the agent
            # used just to return an address for the observed window.
            pairs.pop(key, None)
            value = {**value, 'key': None, 'reference_status': 'unavailable',
                     'code': 'ref_limit_exceeded', 'message': 'Find the window separately.'}
    missing_page_refs = set()
    for obj in extra_pages:
        key = obj['key']
        if key in pairs or len(pairs) < registry.limit:
            pairs[key] = obj.get('handle') or registry.get(key)
        else:
            missing_page_refs.add(key)
    # Window observations are optional readback of an already attempted action.
    # Keep the target usable; prefer the current window when only one more ref fits.
    missing_window_refs = []
    if isinstance(payload.get('observed'), dict) and payload['observed'].get('kind') == 'active_window':
        for field in ('value_after', 'value_before'):
            key = payload.get(field)
            if not _collection.is_object_key(key):
                continue
            if key in pairs or len(pairs) < registry.limit:
                pairs.setdefault(key, registry.get(key))
                echoes[field] = key
            else:
                missing_window_refs.append(field)
    # Optional diagnostics must not turn an already attempted mutation into ref_limit_exceeded.
    for envelope in envelopes:
        for obj in _failure_objects(envelope.get('failure_context', {})):
            if obj['key'] in pairs or len(pairs) < registry.limit:
                pairs[obj['key']] = obj.get('handle') or registry.get(obj['key'])
    refs = registry.publish(pairs)
    def node(obj):
        if isinstance(obj, dict) and obj.get('key') in missing_page_refs:
            return {'ref': None, **{k: v for k, v in obj.items() if k not in ('key', 'handle')},
                    'reference_status': 'unavailable', 'code': 'ref_limit_exceeded',
                    'message': 'The page reference exceeds TC1C_REF_LIMIT. Find the page separately.'}
        if isinstance(obj, dict) and obj.get('key') in missing_cell_refs:
            return {'ref': None, **{k: v for k, v in obj.items() if k not in ('key', 'handle')},
                    'reference_status': 'unavailable', 'code': 'ref_limit_exceeded',
                    'message': 'The editor reference exceeds TC1C_REF_LIMIT. Find the column by name to obtain its reference.'}
        if not isinstance(obj, dict) or obj.get('key') not in refs:
            return obj
        out={'ref': _published_reference(registry,refs,obj['key'],obj.get('handle')),
             **{k: v for k, v in obj.items() if k not in ('key', 'handle')}}
        return _reference_reason(registry,out,obj['key'],obj.get('handle'))
    out = node(payload) if action == 'get_active_window' and objects else dict(payload)
    if action == 'get_active_window' and 'key' in out:
        out['ref'] = out.pop('key')  # unavailable window: null stays null
    if slot and slot in payload:
        out[slot] = [node(v) for v in value] if isinstance(value, list) else node(value)
        if slot == 'window' and isinstance(value, dict) and 'key' in value and value['key'] is None:
            out[slot] = {'ref': None, **{k: v for k, v in value.items() if k not in ('key', 'handle')}}
    for field in snapshot_slots:
        if field in payload:
            out[field] = [node(v) for v in payload[field]]
    if 'interaction_changes' in out and action == 'compare_snapshot':
        changes = []
        for original, row in zip(payload['interaction_changes'], out['interaction_changes']):
            row = dict(row)
            for field in ('current_key', *_CONTEXT_RELATIONS):
                if field in original:
                    row.pop(field, None)
                    row.pop(field[:-3] + 'handle', None)
                    row[field[:-3] + 'ref'] = _published_reference(registry,refs,interaction_relations[id(original)].get(field),original.get(field[:-3]+'handle'))
            changes.append(row)
        out['interaction_changes'] = changes
    if action == 'set_row_values' and 'results' in payload:
        out['results'] = [{**v, 'page': node(v['page'])} if isinstance(v, dict) and 'page' in v else v
                          for v in payload['results']]
    if extra_pages or any('failure_context' in v for v in envelopes) or any('target' in v for v in envelopes[1:]):
        import copy
        out = copy.deepcopy(out)
    for envelope in _envelopes(out, action):
        target = envelope.get('target')
        if isinstance(target, str) and target in refs:
            envelope['target'] = _published_reference(registry,refs,target)
        if isinstance(envelope.get('page'), dict):
            envelope['page'] = node(envelope['page'])
        for obj in _failure_objects(envelope.get('failure_context', {})):
            key = obj.pop('key')
            handle=obj.pop('handle', None)
            obj['ref'] = _published_reference(registry,refs,key,handle)
            _reference_reason(registry,obj,key,handle)
            if obj['ref'] is None:
                obj['reference_status'] = 'unavailable'
    for field, key in echoes.items():
        out[field] = _published_reference(registry,refs,key)
    if historical_target:
        out.update(target=None,reference_status='unavailable',reference_reason='closed_or_stale')
    if missing_window_refs:
        for field in missing_window_refs:
            out[field] = None
        out['observed'] = {**payload['observed'], 'reference_status': 'unavailable',
                           'code': 'ref_limit_exceeded', 'missing_refs': missing_window_refs,
                           'message': 'Window references exceed TC1C_REF_LIMIT. Find the window separately.'}
    if any(key in missing_cell_refs for key in argument_targets.values()):
        out['suggested_call'] = None
    elif argument_targets:
        converted = dict(args)
        for field, key in argument_targets.items():
            converted.pop(field)
            converted['root_ref' if field == 'root_key' else 'ref'] = _published_reference(registry,refs,key,args.get('handle'))
        converted.pop('handle', None)
        out['suggested_call'] = {**suggestion, 'arguments': converted}
    return out
