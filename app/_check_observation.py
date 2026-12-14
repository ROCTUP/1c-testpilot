"""Strict, attempt-local observations for the expected-state actions.

Discovery here is deliberately separate from snapshot capture and from public
reference publication. A native refusal or an unknown layout is not an empty
value, an absent object, or a false property.
"""
from collections import Counter
import time

import guids as G
import tc1c
import _collection
import _code_execution
import _form_observation as F
import _refs
import _snapshots
import _field_batches as B
import _check_matching as M
from _checks import fail, Failure


WINDOW_CLASSES = {'MainFrame', 'SecondaryFrame', 'HomePage'}
NULL_OBJECT = b'\x81\x81\x81\xe0\x4b\x55\x20'
FLAGS = dict(visible=G.CURRENT_VISIBLE, enabled=G.CURRENT_ENABLE, readonly=G.CURRENT_READONLY)


def body(raw, guid, key):
    pos = tc1c._reply_status_offset(raw, guid, expected_receiver=key)
    end = tc1c.result_end(raw)
    if pos is None or end <= pos or raw[pos:pos+3] != b'\x81'*3:
        fail('value_unavailable', 'The reply does not identify a complete successful observation.')
    return raw[pos:end]


def descriptor(raw, guid, key):
    value = body(raw, guid, key)
    if value == NULL_OBJECT:
        return None
    try:
        start = tc1c._reply_status_offset(raw, guid, expected_receiver=key)
        end = tc1c.result_end(raw)
        spans = _collection.confirmed_records(raw, start+3, end, 1, single=True)
        result = _collection.decode_collection(raw[:end], _spans=spans)
        if len(result) == 1 and result[0].get('handle') and _collection.is_object_key(result[0]['key']):
            return result[0]
    except (ValueError, UnicodeError, IndexError):
        pass
    fail('object_state_unavailable', 'The related object descriptor could not be identified.')


def scalar(raw, guid, key, kind):
    data = body(raw, guid, key)
    prop = guid == G.GET_PROPERTY
    value = tc1c.decode_field_text(raw, property_value=prop)
    if value is not None and M.safe_text(value):
        return value
    # Single printable ASCII characters use the compact byte family, e.g.
    # eb 31 for GetEditText of the auto-focused numeric field on 8.3.
    prefix=b'\x81'*3+(b'\xe0\x4b\x53' if prop else b'')
    tail=data[len(prefix):-1] if prop and data.endswith(b' ') else data[len(prefix):] if not prop else b''
    if (data.startswith(prefix) and len(tail)==2 and tail[0] in tc1c._ONE_BYTE_TAGS
            and 0x20<=tail[1]<=0x7e):
        return chr(tail[1])
    empty = b'\x81\x81\x81\xe0\x4b\x53\x81\x20' if prop else b'\x81\x81\x81\xe1'
    if data == empty and (kind == 'InputField' or kind == 'LabelField' and guid != G.GET_EDIT_TEXT
                          or kind == 'SearchStringRepresentation' and guid == G.GET_EDIT_TEXT):
        return ''
    fail('value_unavailable', 'The scalar value is not a confirmed displayed string.')


def combine(differences, values, **details):
    matched = False if False in values else None if None in values else True
    reason=('numeric_value_ambiguous' if any(d.get('reason')=='numeric_value_ambiguous' for d in differences)
            else 'value_unavailable') if matched is None else None
    return M.Outcome(matched, None not in values, details, differences,
                     reason, transient=matched is None)


def compare_property(expected, actual, diff, differences, values, budget):
    before=budget.ambiguity
    value = (actual == expected if type(actual) is bool else None) if type(expected) is bool else M.match_text(expected, actual, budget)
    values.append(value)
    if value is not True:
        ambiguous=value is None and type(expected) is not bool and M.safe_text(actual) and M.rule(expected)[1]=='numeric' and (
            budget.ambiguity is not before or budget.ambiguity==(expected,actual))
        differences.append(dict(diff, expected=expected, actual=actual,
                                reason='numeric_value_ambiguous' if ambiguous else 'value_unavailable' if value is None else 'value_mismatch'))


def property_refusal(exc, *, dynamic=False):
    """An unreadable value is distinct from a lost receiver or unsupported API."""
    if isinstance(exc,tc1c.OperationError):
        if exc.status==7:
            fail('object_state_changed' if dynamic else 'ref_unavailable',
                 'The receiver of a property read is no longer available.',transient=dynamic)
        if exc.status in (10,17):
            raise exc


def same(a, b):
    return bool(a and b and a['key'] == b['key'] and a.get('handle') == b.get('handle'))


def same_window(active, wanted):
    return active == wanted or (wanted.startswith('MainFrame[') and active == 'HomePage' + wanted[len('MainFrame'):])


class Observation:
    def __init__(self, session):
        self.session = session
        self.S, self.c = session.S, session.c
        self.budget = M.Budget(session.guard)
        self.nodes = {}
        self.flags = {}
        self.pages = {}
        self.form_obj = None
        self.window = None

    def native(self, guid, obj=None, *, key=None, handle=None, middle=None, kind='read'):
        self.session.guard()
        if not self.S._guid_available(self.c, guid):
            fail('unsupported_platform_version', 'A native method required by this check is unavailable.')
        if obj is not None:
            key, handle = obj['key'], obj.get('handle')
        r = self.c.send_cmd(guid, key, handle=handle, kind=kind,
                            middle=self.S.RS if middle is None else middle)
        self.session.guard()
        if not r.get('ok'):
            fail('check_state_unavailable', 'The test client refused a required observation.')
        raw = r['raw']
        if kind != 'commit' and tc1c.decode_operation_status(raw, guid, expected_receiver=key) != 0:
            fail('check_state_unavailable', 'The reply did not confirm the requested native method and receiver.')
        return raw

    def structure(self, key=None, *, recursive=True, public=True):
        raw = self.native(G.GET_CHILD_OBJECTS, key=key,
                          middle=self.S.FIND_MIDDLE if recursive else self.S.CHILD_MIDDLE)
        result = F.decode_structure(raw, key)
        for obj in result:
            try:
                tc1c.validate_address(obj['key'],obj.get('handle'))
            except ValueError:
                fail('structure_unavailable','An object descriptor contains an invalid instance address.')
        # A structural reply itself can identify a previously unknown helper.
        filtered = _code_execution.filter_objects(self.c, result)
        return filtered if public else result

    def roots(self, *, public=False):
        result = self.structure(recursive=False, public=public)
        if any(not self.S._WINDOW_KEY_RE.fullmatch(o['key']) or self.S._collection_parent(o['key']) or
               o.get('class') not in WINDOW_CLASSES for o in result):
            fail('window_state_unavailable', 'The window collection includes unrecognized window descriptors.')
        return {o['key']: o for o in result}

    def active(self, *, required=True):
        result = descriptor(self.native(G.GET_ACTIVE_WINDOW, middle=self.S.RC), G.GET_ACTIVE_WINDOW, None)
        if result:
            try:
                tc1c.validate_address(result['key'],result.get('handle'))
            except ValueError:
                fail('window_state_unavailable','The active window descriptor is invalid.')
            if result.get('class') not in WINDOW_CLASSES or not self.S._WINDOW_KEY_RE.fullmatch(result['key']):
                fail('window_state_unavailable', 'The active object is not an addressable work window.')
        if result and _code_execution.protected(self.c, result['key']):
            result = None
        if required and result is None:
            fail('active_window_unavailable', 'No addressable work window could be confirmed.', transient=True)
        return result

    def protect(self, key):
        if _code_execution.protected(self.c, key):
            fail('service_form_protected', 'The addressed window belongs to the Testpilot service.')
        window=key.split('.',1)[0]
        if (getattr(self.c,'_service_guard_installed',False) and
                window not in getattr(self.c,'_service_checked_windows',set())):
            # Resolve the service classification using a complete descriptor
            # collection. Never run the legacy, lenient discovery on a closed ID.
            with _code_execution.internal(self.c):
                objects=self.structure(window,public=False)
            _code_execution.filter_objects(self.c,objects)
            if _code_execution.protected(self.c,window):
                fail('service_form_protected','The addressed window belongs to the Testpilot service.')
            if any(o.get('class')=='ManagedForm' and not o.get('form_name') for o in objects):
                fail('window_identity_unavailable','The window could not be classified safely.')
            self.c._service_checked_windows.add(window)
        _code_execution.guard(self.c, G.GET_CHILD_OBJECTS, key)

    def anchor(self, obj, name):
        previous = self.session.anchor.setdefault(name, (obj['key'], obj.get('handle')))
        if previous != (obj['key'], obj.get('handle')):
            fail('ref_unavailable', 'The original object instance changed during the check.')

    @staticmethod
    def require_object(objects, key, handle=None, cls=None):
        obj = objects.get(key)
        if not obj or (handle is not None and obj.get('handle') != handle):
            fail('ref_unavailable', 'The addressed object is no longer available. Discover it again.')
        if cls is not None and obj.get('class') != cls:
            fail('unsupported_element_type', 'The addressed object must be a ' + cls + '.')
        return obj

    def owner(self, key):
        while key:
            if self.S._key_class(key) == 'ManagedForm':
                return key
            key = self.S._collection_parent(key)
        return None

    def form(self, key=None, handle=None):
        original = self.session.anchor.get('form')
        if original:
            if key and original[0] != key:
                fail('ref_unavailable', 'The original form changed.')
            key, handle = original
        active = self.active(required=False)
        if key is not None and (active is None or self.S._collection_parent(key)!=active['key']):
            # A live explicitly addressed form can wait until the user or
            # an application timer returns to it. Never bind to the unrelated
            # currently active window instead.
            if self.S._key_class(key)!='ManagedForm':
                fail('unsupported_element_type','Address a managed form.')
            parent=self.S._collection_parent(key)
            window=self.require_object(self.roots(),parent)
            self.protect(parent)
            objects={o['key']:o for o in self.structure(parent)}
            original=self.require_object(objects,key,handle,'ManagedForm')
            self.anchor(original,'form')
            self.anchor(window,'form_window')
            fail('inactive_form','The original form is not currently active.',transient=True)
        if active is None:
            fail('active_window_unavailable','No addressable work window could be confirmed.',transient=True)
        self.anchor(active, 'form_window')
        self.window = active
        self.protect(active['key'])
        objects = self.structure(active['key'])
        forms = {o['key']:o for o in objects if o.get('class') == 'ManagedForm'}
        if key is None:
            if len(forms) != 1:
                fail('form_required', 'Pass the address of one managed form.')
            key = next(iter(forms))
        if self.S._collection_parent(key) != active['key']:
            fail('inactive_form', 'The addressed form is not in the original active window.')
        self.form_obj = self.require_object(forms, key, handle, 'ManagedForm')
        self.anchor(self.form_obj, 'form')
        self.nodes = {o['key']:o for o in objects if o['key'] == key or o['key'].startswith(key+'.')}
        _refs.remember_observed(self.c, self.nodes.values(), replace=True)
        return self.form_obj

    def target(self, key, handle=None, cls=None):
        owner = self.owner(key)
        if owner is None:
            fail('unsupported_element_type', 'The target must belong to a managed form.')
        if self.form_obj is None:
            self.form(owner)
        if owner != self.form_obj['key']:
            fail('inactive_form', 'Use elements of a single active managed form.')
        return self.require_object(self.nodes, key, handle, cls)

    def path(self, obj):
        path = []
        key = obj['key']
        while key != self.form_obj['key']:
            node = self.nodes.get(key)
            if not node:
                fail('structure_unavailable', 'An ancestor of the target is unavailable.')
            path.append(node)
            key = self.S._collection_parent(key)
        return path

    def flag(self, obj, guid):
        data = body(self.native(guid, obj), guid, obj['key'])
        if data not in (b'\x81\x81\x81\xe1', b'\x81\x81\x81\xe2'):
            fail('value_unavailable', 'The platform did not return a confirmed boolean property.')
        return data[-1] == 0xe2

    def related(self, obj, guid):
        result = descriptor(self.native(guid, obj, middle=self.S.RC), guid, obj['key'])
        if result is not None:
            known = self.nodes.get(result['key'])
            if not same(result, known):
                fail('object_state_changed', 'The related element changed during observation.', transient=True)
            return known
        return None

    def page(self, group):
        if group.get('type') != 'Pages':
            fail('page_state_unavailable', 'The page group could not be identified.')
        key = group['key']
        if key not in self.pages:
            page = self.related(group, G.GET_CURRENT_PAGE)
            if not page or page.get('type') != 'Page' or self.S._collection_parent(page['key']) != key:
                fail('page_state_unavailable', 'The current page could not be confirmed.')
            self.pages[key] = page
        return self.pages[key]

    def own_flag(self, obj, prop):
        cache_key = obj['key'],prop
        if cache_key not in self.flags:
            if obj.get('class') not in _snapshots.FLAG_CLASSES[prop]:
                fail('unsupported_element_type', 'This element has no supported ' + prop + ' property.')
            self.flags[cache_key] = self.flag(obj, FLAGS[prop])
        return self.flags[cache_key]

    def effective(self, obj, prop):
        path = self.path(obj)
        if obj.get('class') not in _snapshots.FLAG_CLASSES[prop]:
            fail('unsupported_element_type', 'This element has no supported ' + prop + ' property.')
        # Inactive pages are provably hidden even where CurrentVisible is true.
        unknown = None
        for node in path:
            if node.get('class') == 'Group' and node.get('type') is None:
                unknown=Failure('page_state_unavailable','A containing group has an unknown type.')
            if node.get('type') == 'Page':
                parent = self.nodes.get(self.S._collection_parent(node['key']))
                try:
                    if not parent:
                        fail('page_state_unavailable','The page group could not be identified.')
                    if not same(self.page(parent), node):
                        return False
                except (Failure,tc1c.OperationError) as exc:
                    if isinstance(exc,tc1c.OperationError) and exc.status==7:raise
                    if isinstance(exc,Failure) and exc.code not in ('page_state_unavailable','value_unavailable','object_state_unavailable'):
                        raise
                    unknown=exc
        for name in ('visible', 'enabled') if prop == 'enabled' else ('visible',):
            for node in reversed(path):
                if name == 'enabled':
                    from _report_settings_layout import service_ancestor
                    if service_ancestor(obj, node, self.form_obj, self.nodes):
                        continue
                if node.get('class') in _snapshots.FLAG_CLASSES[name]:
                    try:
                        if self.own_flag(node, name) is False:
                            return False
                    except (Failure,tc1c.OperationError) as exc:
                        if isinstance(exc,tc1c.OperationError) and exc.status==7:raise
                        if isinstance(exc,Failure) and exc.code!='value_unavailable':
                            raise
                        unknown = exc
        if unknown:
            raise unknown
        return True

    def text(self, obj, prop='text'):
        guid = {'text':G.GET_DISPLAYED_TEXT,'presentation':G.GET_PROPERTY,'edit_text':G.GET_EDIT_TEXT}[prop]
        value = scalar(self.native(guid, obj, middle=self.S.RC if prop=='presentation' else self.S.RS),
                       guid,obj['key'],obj.get('type'))
        from _action_observation import scalar as retain
        retain(self.c, obj['key'], obj.get('handle'), prop, value, kind=obj.get('type'))
        return value

    def current(self):
        obj = self.related(self.form_obj, G.FORM_GET_CURRENT_ITEM)
        return obj

    def verify_form(self, objects=(), *, flags=False, dynamic=()):
        current = self.active()
        if not same(current, self.window):
            fail('inactive_form', 'The active work window changed during observation.')
        fresh = {o['key']:o for o in self.structure(current['key'])}
        self.require_object(fresh, self.form_obj['key'], self.form_obj['handle'], 'ManagedForm')
        needed = {n['key']:n for obj in objects for n in self.path(obj)}
        fixed = {n['key'] for obj in objects if obj['key'] not in dynamic for n in self.path(obj)}
        for key, old in needed.items():
            new = fresh.get(key)
            if not same(old,new) and key in fixed:
                fail('ref_unavailable','An addressed element or ancestor disappeared or was replaced.')
            if not same(old, new) or any(old.get(p) != new.get(p) for p in ('class','type','name','title')):
                fail('object_state_changed', 'An observed element or ancestor was rebuilt.', transient=True)
        pages = self.pages
        self.pages = {}
        for key, old in pages.items():
            new = self.require_object(fresh, key, self.nodes[key]['handle'])
            if not same(self.page(new), old):
                fail('page_state_changed', 'The active page changed during observation.', transient=True)
        if flags:
            for (key, prop), old in self.flags.items():
                if self.flag(fresh[key], FLAGS[prop]) != old:
                    fail('object_state_changed', 'An observed availability property changed.', transient=True)
        self.nodes = {k:v for k,v in fresh.items() if k==self.form_obj['key'] or k.startswith(self.form_obj['key']+'.')}

    def clean_form(self):
        # Never accept a pending text buffer as a side effect of a check.
        if any(getattr(self.c,k,None) for k in ('_pending_text_input','_pending_text_value','_pending_text_owner',
                                              '_pending_area_edits')):
            fail('input_pending', 'Finish or explicitly cancel pending input before changing UI state.')
        obj = self.current()
        if not obj:
            return
        table_key = obj['key'] if obj.get('class')=='Table' else self.S._table_owner(obj['key'])
        if table_key:
            table = self.require_object(self.nodes, table_key, cls='Table')
            if self.flag(table, G.CURRENT_MODE_IS_EDIT):
                fail('row_edit_pending', 'Finish or explicitly cancel row editing first.')
        elif obj.get('type') == 'InputField':
            if self.text(obj,'edit_text') != self.text(obj,'presentation'):
                fail('input_pending', 'Finish or explicitly cancel unfinished field input.')
        elif obj.get('type') == 'SpreadsheetDocumentField':
            if self.flag(obj,G.CURRENT_MODE_IS_EDIT_FIELD):
                fail('input_pending', 'Finish or explicitly cancel the spreadsheet cell editor.')
        elif obj.get('type') in ('TextDocumentField','FormattedDocumentField','HTMLDocumentField'):
            fail('edit_state_unavailable','Finish document input and focus a normal form element before changing selection.')

    def check_fields(self, args):
        entries=args['checks']
        owners={self.owner(e['key']) for e in entries if e.get('key')}
        if None in owners or len(owners)>1 or args.get('key') and owners and owners!={args['key']}:
            fail('invalid_arguments', 'All checks must address elements in the same managed form.')
        form = self.form(args.get('key') or next(iter(owners),None),args.get('handle'))
        bindings=[]; seen=set(); differences=[]; values=[]
        missing_names=[]
        for index,entry in enumerate(entries):
            if 'name' in entry:
                candidates=[o for o in self.nodes.values() if o!=form and o.get('name')==entry['name']]
                if len(candidates)>1:
                    fail('ambiguous_field', 'The field name is not unique.', index=index)
                if not candidates:
                    missing_names.append(entry['name'])
                    differences.append(dict(index=index,name=entry['name'],reason='field_not_found'))
                    values.append(False);continue
                obj=candidates[0]
            else:
                obj=self.target(entry['key'],entry.get('handle'))
            if obj['key'] in seen:
                fail('duplicate_target','Check each element only once.',index=index)
            seen.add(obj['key']); bindings.append((index,entry,obj))
            if self.S._table_owner(obj['key']) and obj.get('class')=='EditField':
                fail('unsupported_element_type','Use check_rows(scope="current") to check table cells.',index=index)
        for index,entry,obj in bindings:
            observed={}
            for prop,expected in entry.items():
                if prop in ('name','key','handle'):
                    continue
                def text(p):
                    if p not in observed:
                        observed[p]=self.text(obj,p)
                    return observed[p]
                try:
                    if prop in ('visible','enabled'):
                        actual=self.effective(obj,prop)
                    elif prop=='readonly':
                        actual=self.own_flag(obj,prop)
                    elif prop=='checked' and obj.get('class')=='Button':
                        actual=self.flag(obj,G.CURRENT_CHECK)
                    else:
                        if obj.get('class')!='EditField' or obj.get('type') not in B.SCALAR_KINDS:
                            fail('unsupported_element_type','The element has no supported scalar field value.',index=index,property=prop)
                        if prop=='checked':
                            if obj.get('type')!='CheckBoxField':
                                fail('unsupported_element_type','checked requires a checkbox or a checkable button.',index=index)
                            actual=B.checkbox_state(text('text'))
                        else:
                            actual=bool(text('text').strip()) if prop=='filled' else text(prop)
                except (Failure,tc1c.OperationError,B.Failure) as exc:
                    property_refusal(exc,dynamic='name' in entry)
                    if not isinstance(exc,tc1c.OperationError) and exc.code not in (
                            'value_unavailable','page_state_unavailable','object_state_unavailable','checkbox_state_unavailable'):
                        raise
                    actual=None
                compare_property(expected,actual,dict(index=index,name=obj.get('name'),property=prop),
                                 differences,values,self.budget)
        self.verify_form([obj for _,_,obj in bindings],flags=True,
                         dynamic={obj['key'] for _,entry,obj in bindings if 'name' in entry})
        if any(o.get('name') in missing_names for o in self.nodes.values()):
            fail('object_state_changed','A requested field appeared during observation.',transient=True)
        return combine(differences,values,checked_fields=len(entries))

    def check_form_state(self,args):
        form=self.form(args.get('key'),args.get('handle'))
        expected=args['expected_state']; differences=[];values=[];targets=[]
        initial_current=None
        modified=None
        current_known=False
        missing_groups=[]
        if 'modified' in expected:
            try:
                modified=self.flag(form,G.CURRENT_MODIFIED)
            except (Failure,tc1c.OperationError) as exc:
                property_refusal(exc)
                if isinstance(exc,Failure) and exc.code not in ('value_unavailable','unsupported_platform_version'):raise
            compare_property(expected['modified'],modified,dict(property='modified'),differences,values,self.budget)
        if 'current_element' in expected:
            try:
                initial_current=self.current()
                current_known=True
            except (Failure,tc1c.OperationError) as exc:
                property_refusal(exc)
                if isinstance(exc,Failure) and exc.code not in ('object_state_unavailable','value_unavailable'):raise
            actual=initial_current.get('name') if initial_current else None
            compare_property(expected['current_element'],actual,dict(property='current_element'),differences,values,self.budget)
            if initial_current:targets.append(initial_current)
        for item in expected.get('current_pages',[]):
            groups=[o for o in self.nodes.values() if o.get('name')==item['group'] and o.get('type')=='Pages']
            if len(groups)>1:
                fail('page_group_unavailable','Specify the exact name of a unique page group.',group=item['group'])
            if not groups:
                missing_groups.append(item['group'])
                compare_property(item['page'],None,dict(property='current_page',group=item['group']),differences,values,self.budget)
                continue
            group=groups[0];targets.append(group)
            try:
                page=self.page(group);targets.append(page)
            except (Failure,tc1c.OperationError) as exc:
                property_refusal(exc,dynamic=True)
                if isinstance(exc,Failure) and exc.code not in ('page_state_unavailable','object_state_unavailable','value_unavailable'):raise
                page=None
            compare_property(item['page'],page.get('name') if page else None,dict(property='current_page',group=item['group']),
                             differences,values,self.budget)
        self.verify_form(targets,dynamic={obj['key'] for obj in targets})
        if any(o.get('type')=='Pages' and o.get('name') in missing_groups for o in self.nodes.values()):
            fail('page_state_changed','A requested page group appeared during observation.',transient=True)
        if modified is not None and self.flag(form,G.CURRENT_MODIFIED)!=modified:
            fail('form_state_changed','The modified flag changed during observation.',transient=True)
        if current_known and self.current()!=initial_current:
            fail('form_state_changed','The current element changed during observation.',transient=True)
        return combine(differences,values)

    def app_objects(self, roots):
        elements=self.structure(public=False)
        self.uncertain_public=set()
        if getattr(self.c,'_service_guard_installed',False):
            for obj in elements:
                if obj.get('class')=='ManagedForm' and not obj.get('form_name'):
                    self.uncertain_public.add(obj['key'].split('.',1)[0])
        out=dict(roots)
        for obj in elements:
            key=obj['key']
            if key in out and obj!=out[key]:
                fail('structure_unavailable','Conflicting descriptions of an application object were returned.')
            if key.split('.',1)[0] not in roots:
                fail('structure_unavailable','An object belongs to an unobserved window.')
            out[key]=obj
        return {k:v for k,v in out.items() if not _code_execution.protected(self.c,k)}

    def check_objects(self,args):
        root=args.get('root_key')
        if args['scope']=='application':
            roots=self.roots()
            objects=self.app_objects(roots)
            if F.structure_signature(self.roots().values())!=F.structure_signature(roots.values()):
                fail('window_state_changed','The window collection changed.',transient=True)
        elif root:
            roots=self.roots()
            window_key=root.split('.',1)[0]
            self.require_object(roots,window_key)
            self.protect(window_key)
            before={**roots,**{o['key']:o for o in self.structure(window_key)}}
            parent=self.require_object(before,root,args.get('_root_handle'))
            self.anchor(parent,'object_root')
            objects={o['key']:o for o in self.structure(root)}
            after={**self.roots(),**{o['key']:o for o in self.structure(window_key)}}
            if not same(parent,after.get(root)):
                fail('ref_unavailable','The original search root disappeared or changed.')
        else:
            window=self.active(); self.anchor(window,'object_root'); self.protect(window['key'])
            objects={o['key']:o for o in self.structure(window['key'])}
            if not same(window,self.active()):
                fail('window_state_changed','The active search window changed.',transient=True)
        for prop,known in (('cls',_collection.known_classes()),('type',_collection.known_types())):
            name=args[prop]; attr='class' if prop=='cls' else prop
            if name and name not in known and not any(o.get(attr)==name for o in objects.values()):
                fail('invalid_filter','The '+prop+' filter is not a known native value.',filter=prop,value=name)
        lower=upper=0
        for o in objects.values():
            matches=[]
            for prop in ('name','title','cls','type'):
                wanted=args[prop]
                if wanted is None:continue
                attr='class' if prop=='cls' else prop
                actual=o.get(attr)
                if actual is None:
                    val=False if prop=='type' and o.get('class') in _collection.known_classes() and o.get('class') not in _collection._TYPE_BY_CLASS else None
                else:
                    val=M.match_name(wanted,actual,self.budget) if prop in ('name','title') else actual==wanted
                matches.append(val)
            if False not in matches:
                upper+=1
                if None not in matches and o['key'].split('.',1)[0] not in getattr(self,'uncertain_public',()):
                    lower+=1
        result=M.count_result(args['expected_count'],lower,upper,complete=lower==upper)
        result.transient=True
        return result

    def check_choice_list(self,args):
        obj=self.target(args['key'],args.get('handle'),'EditField')
        kind=obj.get('type')
        if kind not in ('InputField','RadioButtonField'):
            fail('unsupported_element_type','Choice lists require an input or radio-button field.')
        if not self.effective(obj,'enabled'):
            fail('target_not_available','The choice field is not available.',transient=True)
        source=args['source']
        focused=None; edit=None; table=None; row=None
        row_indices={}
        if kind=='RadioButtonField':
            if source=='open':fail('unsupported_element_type','Radio options are a configured choice list.')
            source='radio'
        else:
            focused=self.current()
            opened=self.flag(obj,G.DROP_LIST_IS_OPEN)
            table_key=self.S._table_owner(obj['key'])
            owner_focus=same(focused,obj) or bool(table_key and focused and focused['key']==table_key)
            if opened:
                if source=='configured' or not owner_focus:
                    fail('choice_list_unavailable','The requested list is not the open list of this editor.',transient=True)
                source='open'
                if table_key:
                    from _check_tables import Reader
                    table=self.target(table_key,cls='Table')
                    if not self.flag(table,G.CURRENT_MODE_IS_EDIT) or not same(self.related(table,G.GET_CURRENT_ITEM),obj):
                        fail('choice_list_unavailable','The current column editor is unconfirmed.')
                    reader=Reader(self,table,allow_edit=True)
                    row=reader.current()
                    row_indices=dict(reader.index_witness)
                    if not row or not row[0] and not row_indices or any(v is None for v in row[0].values()):
                        fail('choice_list_unavailable','The current row could not be identified.')
                edit=self.text(obj,'edit_text')
            else:
                if source=='open':
                    fail('choice_list_unavailable','The addressed drop-down list is not open.',transient=True)
                source='configured'
        raw=self.native(G.GET_CHOICE_LIST,obj,kind='read818',middle=self.S.CHOICE_READ)
        try:items=tc1c.decode_complete_rows(raw,choices=True,expected_receiver=obj['key'])
        except ValueError:fail('choice_list_unavailable','The native choice list is not completely readable.')
        self.verify_form([obj],flags=True)
        if source!='radio':
            if self.flag(obj,G.DROP_LIST_IS_OPEN)!=(source=='open') or not (self.current()==focused):
                fail('choice_list_changed','The choice editor or list changed during observation.',transient=True)
            if source=='open' and edit!=self.text(obj,'edit_text'):
                fail('choice_list_changed','The choice editor value changed.',transient=True)
            if table and (not self.flag(table,G.CURRENT_MODE_IS_EDIT) or not same(self.related(table,G.GET_CURRENT_ITEM),obj)
                          or reader.current(indices=row_indices)!=row
                          or any(reader.index_witness.get(i)!=v for i,v in row_indices.items())):
                fail('choice_list_changed','The current choice row changed.',transient=True)
        result=M.set_result(args['expected_items'],[i['text'] for i in items],
                            mode=args['mode'],ordered=args['ordered'],budget=self.budget)
        result.details['source']=source
        result.transient=True
        return result

    def window_target(self,args):
        key=args.get('key')
        original=self.session.anchor.get('message_window')
        if original: key=original[0]
        if key is None:
            key=self.active()['key']
        if not self.S._WINDOW_KEY_RE.fullmatch(key) or self.S._key_class(key) not in WINDOW_CLASSES:
            fail('invalid_window','Pass a window address, not an element.')
        self.protect_known(key)
        obj=self.require_object(self.roots(),key,args.get('handle'))
        self.protect(key)
        self.anchor(obj,'message_window')
        return obj

    def protect_known(self,key):
        if _code_execution.protected(self.c,key):
            fail('service_form_protected','The addressed window belongs to the Testpilot service.')

    def messages(self, obj):
        try:
            raw=self.native(G.GET_USER_MESSAGE_TEXTS,key=obj['key'],middle=self.S.RC)
        except tc1c.OperationError as exc:
            if exc.status==17:return None
            raise
        result=tc1c.decode_user_messages(raw,expected_receiver=obj['key'])
        if result is None:
            fail('user_messages_unavailable','The message list is not completely readable.')
        return result

    def panel_guard(self, obj):
        if not same(self.require_object(self.roots(),obj['key']),obj) or not same(self.active(),obj):
            fail('keyboard_window_changed','The original message window is not active.')
        self.protect(obj['key'])
        self.form()
        self.clean_form()

    def open_messages(self,obj):
        import _keyboard
        effects=self.session.effects
        effects.update(shortcut_sent=False,panel_restore_attempted=False,panel_restored=None)
        if not self.S._guid_available(self.c,G.CLOSE_USER_MESSAGES_PANEL):
            fail('unsupported_platform_version','Opening a closed panel requires support for restoring it.')
        self.panel_guard(obj)
        self.session.mutation()
        self.panel_guard(obj)
        existing=self.messages(obj)
        if existing is not None:
            return existing
        try:
            effects['shortcut_sent']=None
            _keyboard.send_shortcut(self.S,self.c,obj['key'],('CTRL','SHIFT','Z'))
            effects['shortcut_sent']=True
        except _keyboard.KeyboardError as exc:
            if exc.code in ('keyboard_platform_unsupported','keyboard_remote_client','keyboard_client_changed',
                            'keyboard_window_not_active','keyboard_window_not_foreground','keyboard_window_changed',
                            'keyboard_window_unavailable','keyboard_key_unavailable','keyboard_keys_pressed',
                            'keyboard_permission_required','keyboard_deadline_exceeded'):
                effects['shortcut_sent']=False
            fail(exc.code,str(exc),**getattr(exc,'details',{}))
        end=time.monotonic()+2
        while True:
            self.panel_guard(obj)
            result=self.messages(obj)
            if result is not None:break
            if time.monotonic()>=end:
                fail('message_panel_not_opened','The panel is not readable; messages may not have been produced yet. Absence could not be confirmed.')
            time.sleep(.05)
        try:
            for kind in ('action','commit'):
                self.panel_guard(obj)
                if self.messages(obj) is None:
                    fail('message_panel_restore_failed','The message panel changed before restoration.')
                effects['panel_restore_attempted']=True
                if kind=='action':effects['unsettled_native_action']=True
                self.native(G.CLOSE_USER_MESSAGES_PANEL,key=obj['key'],middle=b'',kind=kind)
                if kind=='commit':effects.pop('unsettled_native_action',None)
            self.panel_guard(obj)
            effects['panel_restored']=self.messages(obj) is None
            if not effects['panel_restored']:
                fail('message_panel_restore_failed','The closed state could not be confirmed.')
        except (OSError,RuntimeError,ValueError) as exc:
            fail('message_panel_restore_failed',str(exc))
        return result

    def check_user_messages(self,args,*,final_panel=False):
        obj=self.window_target(args)
        messages=self.messages(obj)
        if messages is None and final_panel:
            messages=self.open_messages(obj)
        if not same(obj,self.require_object(self.roots(),obj['key'])):
            fail('ref_unavailable','The original message window changed.')
        if messages is None:
            return M.Outcome(None,False,dict(actual_count=None,closed_status=17),
                reason='user_messages_unavailable',transient=True)
        return M.set_result(args['expected_messages'],messages,mode=args['mode'],ordered=args['ordered'],budget=self.budget)

    def check_window(self,args):
        roots=self.roots()
        key=args.get('key');state=args['window_state']
        if key:
            if not self.S._WINDOW_KEY_RE.fullmatch(key) or self.S._key_class(key) not in WINDOW_CLASSES:
                fail('invalid_window','Pass a window address.')
            self.protect_known(key)
            target=roots.get(key)
            if target:
                self.require_object(roots,key,args.get('handle'))
                self.protect(key); self.anchor(target,'checked_window')
            elif state=='closed':
                known=self.session.anchor.get('checked_window')
                entry=_refs.for_client(self.c)._entries.get(key)
                composition=tc1c.UI_COMPOSITION.get()
                observed=(composition.known.get(key) if composition is not None and composition.c is self.c else None)
                witness=observed and (args.get('handle') is None or observed.get('handle')==args['handle'])
                if not known and not witness and (entry is None or args.get('handle') is not None and entry[1]!=args['handle']):
                    fail('window_identity_unverified','Discover the window in this connection before checking its closing.')
                if any(same_window(k,key) or same_window(key,k) for k in roots):
                    fail('window_state_unavailable','A related main/home window is still present.')
                return M.Outcome(True,True)
            elif state=='active' and any(same_window(k,key) for k in roots):
                alias=next(o for k,o in roots.items() if same_window(k,key))
                self.require_object(roots,alias['key'],args.get('handle'))
                self.protect(alias['key'])
                self.anchor(dict(alias,key=key),'checked_window')
            else:
                fail('ref_unavailable','The original addressed window is no longer open.')
        active=self.active(required=False) if state=='active' else None
        if state=='active':
            root=roots.get(active['key']) if active else None
            if root is None and active and active['class']=='HomePage':
                main='MainFrame'+active['key'][len('HomePage'):]
                related=roots.get(main)
                if related and related.get('handle')==active.get('handle'):
                    root=dict(related,key=active['key'])
            if not active or not same(active,root):
                fail('window_state_unavailable','The active window is not confirmed by the window collection.',transient=True)
        candidates=([active] if active else list(roots.values()))
        decisions=[]; witnessed=[];form_witness={}
        for obj in candidates:
            if key and not (same_window(obj['key'],key) if state=='active' else obj['key']==key):
                continue
            if _code_execution.protected(self.c,obj['key']):continue
            criteria=[]
            if args['window_title'] is not None:
                criteria.append(M.match_text(args['window_title'],obj.get('title'),self.budget))
            if False in criteria:
                decisions.append(False)
                continue
            try:
                self.protect(obj['key'])
            except Exception as exc:
                if not key and (getattr(exc,'code',None)=='service_form_protected' or
                                isinstance(exc,_code_execution.Failure) and exc.result.get('code')=='service_form_protected'):
                    continue
                if not key and (isinstance(exc,(_snapshots.Failure,tc1c.OperationError)) or
                                isinstance(exc,Failure) and exc.code in ('window_identity_unavailable','structure_unavailable',
                                    'value_unavailable','object_state_unavailable')):
                    decisions.append(None)
                    continue
                raise
            if args['form_name'] is not None and False not in criteria:
                try:
                    forms=[o for o in self.structure(obj['key']) if o.get('class')=='ManagedForm']
                    form_witness[obj['key']]={(f['key'],f.get('handle'),f.get('form_name')) for f in forms}
                    matches=[M.match_text(args['form_name'],f.get('form_name'),self.budget) for f in forms]
                except (_snapshots.Failure,tc1c.OperationError):
                    matches=[None]
                criteria.append(True if True in matches else None if None in matches else False)
            decision=False if False in criteria else None if None in criteria else True
            decisions.append(decision)
            if decision is True:witnessed.append(obj)
        if F.structure_signature(self.roots().values())!=F.structure_signature(roots.values()):
            fail('window_state_changed','The open window collection changed.',transient=True)
        for window,old in form_witness.items():
            new={(f['key'],f.get('handle'),f.get('form_name')) for f in self.structure(window) if f.get('class')=='ManagedForm'}
            if old!=new:
                fail('window_state_changed','An observed window form changed.',transient=True)
        if state=='active':
            later=self.active(required=False)
            if not same(active,later) or (args['window_title'] is not None and active.get('title')!=later.get('title')):
                fail('window_state_changed','The active window or its title changed.',transient=True)
        exists=True if True in decisions else None if None in decisions else False
        matched=(not exists if state=='closed' else exists) if exists is not None else None
        return M.Outcome(matched,exists is not None and None not in decisions,
            dict(window_state=state,observed_title=(witnessed[0].get('title') if witnessed else active.get('title') if active else None)),
            [] if matched is True else [dict(reason='window_state_mismatch' if matched is False else 'window_state_unavailable')],
            'window_state_unavailable' if matched is None else None,transient=True)

    def area(self,obj,guid,address):
        raw=self.native(guid,obj,middle=tc1c.mk_area(address))
        data=body(raw,guid,obj['key'])
        prefix=b'\x81'*3+tc1c._enc_like(0xf0,address)
        if not data.startswith(prefix):
            fail('cell_value_unavailable','The area reply did not confirm its address.')
        value=data[len(prefix):]
        if value==b'\x81':return None
        size,text=tc1c._text_at(value,0)
        if not size or size!=len(value):
            fail('cell_value_unavailable','The area text layout is unavailable.')
        return text

    def dimensions(self,obj):
        sizes=[]
        for guid in (G.GET_DOC_AREA_VERTICAL_SIZE,G.GET_DOC_AREA_HORIZONTAL_SIZE):
            raw=self.native(guid,obj)
            size=self.S._area_size(raw,[])
            if type(size) is not int or size<0:
                fail('document_bounds_unavailable','The spreadsheet size could not be confirmed.')
            sizes.append(size)
        return tuple(sizes)

    def check_cells(self,args):
        obj=self.target(args['key'],args.get('handle'),'EditField')
        if obj.get('type')!='SpreadsheetDocumentField':
            fail('unsupported_element_type','check_cells requires a spreadsheet document field.')
        if not self.effective(obj,'visible'):
            fail('target_not_available','The document is not on a visible active page.',transient=True)
        height,width=self.dimensions(obj)
        merged={};texts={};differences=[];values=[]
        can_merge=self.S._guid_available(self.c,G.INCLUDED_IN_MERGED_AREA)
        for item in args['cells']:
            address=item['address'];span=self.S._document_span(address)
            coords=span or self.S._document_cell(address)*2
            if coords[2]>height or coords[3]>width:
                differences.append(dict(address=address,reason='cell_out_of_bounds'))
                values.append(False);continue
            anchor='R%dC%d'%coords[:2]; area=None
            try:
                if can_merge:
                    if anchor not in merged:
                        merged[anchor]=self.area(obj,G.INCLUDED_IN_MERGED_AREA,anchor)
                    area=merged[anchor]
                    if area is not None:
                        rectangle=self.S._document_span(area)
                        if not rectangle or not (rectangle[0]<=coords[0]<=rectangle[2]<=height and rectangle[1]<=coords[1]<=rectangle[3]<=width):
                            fail('cell_value_unavailable','The merged rectangle is not confirmed inside the document.')
                        anchor='R%dC%d'%rectangle[:2]
                    if span and area!=address:
                        differences.append(dict(address=address,reason='cell_not_merged_area',actual=area))
                        values.append(False);continue
                elif span:fail('unsupported_platform_version','Merged-area checks require platform 8.3.25 or later.')
                if anchor not in texts:
                    value=self.area(obj,G.GET_AREA_TEXT,anchor)
                    if value is None and not can_merge:
                        fail('cell_value_unavailable','An empty area cannot be distinguished from a merged cell on this platform.')
                    texts[anchor]='' if value is None else value
                actual=texts[anchor]
            except (Failure,tc1c.OperationError) as exc:
                property_refusal(exc)
                if isinstance(exc,Failure) and exc.code not in ('cell_value_unavailable','value_unavailable'):raise
                actual=None
            compare_property(item['text'],actual,dict(address=address,anchor=anchor,merged_area=area),
                             differences,values,self.budget)
        self.verify_form([obj],flags=True)
        if self.dimensions(obj)!=(height,width) or any(self.area(obj,G.INCLUDED_IN_MERGED_AREA,a)!=m for a,m in merged.items()):
            fail('document_state_changed','The document bounds or merged areas changed.',transient=True)
        return combine(differences,values,checked_cells=len(args['cells']))
