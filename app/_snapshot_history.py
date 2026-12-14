"""Read immutable form observations. Historical node IDs are not UI addresses."""
import json
from collections import Counter

import _snapshots as snapshots
import _form_observation as observation
import _snapshot_tables as tables
import _form_details


STRUCTURE = ('name', 'title', 'class', 'type', 'form_name', 'url', 'home_page', 'is_main')
RELATIONS = ('current_key', 'current_page_key', 'current_column_key', 'field_key')


def saved_errors(data, context):
    errors = list(data.get('errors', []))
    status = context.get('form_details', {})
    details = status.get('errors', [])
    errors.extend(dict(e, property=e.get('property', 'details')) for e in details if isinstance(e, dict))
    if status.get('complete') is False and not details:
        errors.append(dict(property='details', code=status.get('code', 'form_details_unavailable'),
                           error=status.get('error') or 'The requested form details could not be read.'))
    return errors


class History:
    def __init__(self, S, entry, capture=None):
        self.S, self.entry = S, entry
        self.id = entry['snapshot_id']
        self.form_key = entry['key']
        self.data = json.loads(entry['payload']) if capture is None else capture
        data = self.data
        automatic = entry.get('automatic')
        meta = data.get('history_metadata', {}) if automatic else data
        self.spec = meta.get('spec')
        self.details_schema = _form_details.saved_schema(data)
        self.coverage = meta.get('structural_coverage', 'unknown')
        self.options = (data.get('options') or tables.options(entry.get('include_tables', False), entry.get('max_rows', 500)))
        self.context = data.get('context', {})
        if automatic:
            signature = data.get('auto_signature', {})
            self.root_key = (data.get('root') or {}).get('key') or self.form_key
            self.elements = {o['key']: {**o, '_status': meta.get('status', {}).get(o['key'], {})} for o in data['elements']}
            self.tables = {t['key']: {**t,**({'_row_evidence':meta['table_evidence'][t['key']]}
                           if t['key'] in meta.get('table_evidence',{}) else {})} for t in data.get('table_rows', [])}
            self.options = tables.options(signature.get('include_tables', self.options['include_tables']),
                                          signature.get('max_rows', self.options['max_rows']))
            self.context = {k: data[k] for k in ('current_key', 'current_status', 'current_in_scope', 'pages',
                           'input', 'choices', 'tables', 'documents', 'form_details') if k in data}
            if 'modified' in data.get('form', {}):
                self.context['modified'] = data['form']['modified']
            self.anchors = dict(meta.get('anchors', {}))
            if data.get('root'):
                self.anchors[self.root_key] = data['root']
            self.anchors[self.form_key] = data['form']
        else:
            self.root_key = (self.spec or {}).get('root_key') or self.form_key
            self.elements = data['elements']
            self.tables = data.get('tables', {})
            self.anchors = dict(meta.get('anchors', {}))
            self.anchors[self.form_key] = meta.get('form_metadata') or {
                'key': self.form_key, 'handle': entry.get('handle'), 'title': entry.get('form_title'),
                'class': 'ManagedForm'}
        if self.spec:
            self.properties = tuple(self.spec['captured_properties'])
            self.planned_properties = tuple(self.spec['properties'])
        else:
            self.properties = tuple(snapshots.PROPERTIES)
            self.properties += tuple(p for p in ('modified', 'pages', 'interaction', 'details')
                                     if (p == 'interaction' and 'current_key' in self.context
                                         or p == 'details' and 'form_details' in self.context
                                         or p in ('modified', 'pages') and p in self.context))
            self.planned_properties = self.properties
        self.nodes = {**{k: v for k, v in self.anchors.items() if k not in self.elements}, **self.elements}
        self.ids = {k: f'{self.id}:{i+1}' for i, k in enumerate(self.nodes)}
        self.keys = {v: k for k, v in self.ids.items()}
        self.errors = saved_errors(data, self.context)
        details_status = self.context.get('form_details', {})
        self.complete = bool(data.get('complete'))
        self.coverage_complete = (self.complete and self.coverage == 'verified'
                                  and details_status.get('complete', True)
                                  and details_status.get('coverage_complete', True)
                                  and not any(isinstance(o.get('details'), dict) and o['details'].get('choice_list_truncated')
                                              for o in self.elements.values())
                                  and all(t.get('status') in ('read', 'skipped') for t in self.tables.values()))

    def node(self, key):
        return self.ids.get(key)

    def key(self, node_id):
        if node_id not in self.keys:
            raise snapshots.Failure('snapshot_node_unavailable', 'The node_id does not belong to this saved snapshot.')
        return self.keys[node_id]

    def summary(self):
        spec = self.spec
        scope = {k: v for k, v in spec.items() if k not in ('root_key', 'root_handle', 'details_schema')} if spec else {
            'profile': 'legacy', 'properties': list(self.properties),
            'scope': 'form' if self.root_key == self.form_key else 'subtree',
            **self.options,
            **{k: v for k, v in self.data.get('auto_signature', {}).items()
               if k in ('visible_only', 'include_commands')}}
        return dict(snapshot_id=self.id, automatic=bool(self.entry.get('automatic')),
                    form_title=self.entry.get('form_title'), form_node_id=self.node(self.form_key),
                    root_node_id=self.node(self.root_key), created_at=self.entry.get('created_at'),
                    observation=scope, captured_properties=list(self.properties),
                    complete=self.complete, structural_coverage=self.coverage,
                    coverage_complete=self.coverage_complete, element_count=len(self.elements),
                    table_count=len(self.tables), error_count=len(self.errors))

    def description(self, key):
        item = self.nodes[key]
        return {p: item[p] for p in STRUCTURE if p in item}

    def status(self, key, prop):
        item = self.elements[key]
        if prop in STRUCTURE:
            return 'read' if prop in item else 'skipped'
        if prop not in self.properties:
            return 'not_captured'
        if prop == 'details' and self.entry.get('automatic') and prop not in item.get('_status', {}):
            if isinstance(item.get(prop), dict):
                return 'partial' if item[prop].get('choice_list_truncated') else 'read'
            return 'error' if not self.context.get('form_details', {}).get('complete') else 'skipped'
        return item.get('_status', {}).get(prop, 'read' if prop in item else 'not_captured')

    def element(self, key, properties):
        row = dict(node_id=self.node(key), **self.description(key))
        parent = self.S._collection_parent(key)
        row['parent_node_id'] = self.node(parent)
        if parent and parent not in self.ids:
            row['parent_outside_scope'] = True
        if key not in self.elements:
            return dict(row, outside_projection=True)
        item = self.elements[key]
        props = [p for p in properties if p in item]
        row.update({p: item[p] for p in props})
        if properties:
            row.update({p + '_status': self.status(key, p) for p in properties})
        return row

    def path_depth(self, key, root):
        distance = 0
        while key:
            if key == root:
                return distance
            key = self.S._collection_parent(key)
            distance += 1
        return None

    def iter_elements(self, node_id, depth, name, title, cls, type_, properties):
        root = self.key(node_id) if node_id is not None else self.root_key
        keys = self.elements
        if node_id is not None and root not in keys:
            keys = (root, *keys)
        nm, tm = self.S._name_matcher(name), self.S._name_matcher(title)
        for key in keys:
            distance = self.path_depth(key, root)
            if distance is None or depth is not None and distance > depth:
                continue
            item = self.nodes[key]
            if ((nm and not nm.match(item.get('name') or '')) or (tm and not tm.match(item.get('title') or ''))
                    or cls is not None and cls != item.get('class') or type_ is not None and type_ != item.get('type')):
                continue
            yield self.element(key, properties)

    def relation(self, row, prop, key):
        name = 'node_id' if prop == 'key' else prop[:-3] + 'node_id'
        row[name] = self.node(key)
        if key is not None and key not in self.ids:
            row[name + '_unavailable'] = True

    def historical(self, obj):
        out = {k: v for k, v in obj.items() if not k.startswith('_') and k not in ('key', 'handle', 'ref', 'parent_key', *RELATIONS)}
        for prop in ('key', 'parent_key', *RELATIONS):
            if prop in obj:
                self.relation(out, prop, obj[prop])
        return out

    def table(self, key):
        row = self.historical(self.tables[key])
        stored = row.pop('rows', None)
        row.update(stored_count=len(stored) if isinstance(stored, list) else 0,
                   truncated=row['status'] == 'truncated', complete=row['status'] == 'read')
        return row

    def interaction_records(self):
        """Yield stable logical record identities and their native stored values."""
        context = self.context
        if 'modified' in context:
            yield ('modified', self.form_key), dict(key=self.form_key, modified=context['modified'])
        if 'current_key' in context:
            yield ('focus', self.form_key), {k: context[k] for k in
                ('current_key', 'current_in_scope', 'current_status') if k in context}
        if context.get('input'):
            yield ('input', context['input']['key']), context['input']
        for slot, kind in (('pages', 'page'), ('tables', 'table'), ('documents', 'document')):
            for obj in context.get(slot, []):
                yield (kind, obj['key']), obj
        for obj in context.get('choices', []):
            yield ('choice', obj['field_key'], obj['index']), obj
        if 'form_details' in context:
            status = context['form_details']
            yield ('details_status', self.form_key), {
                k: v for k, v in status.items() if k not in ('errors', 'truncated_choice_lists')}
            for i, error in enumerate(status.get('errors', [])):
                yield ('details_error', self.form_key, i), error

    def interaction_rows(self):
        for identity, obj in self.interaction_records():
            yield dict(kind=identity[0], **self.historical(obj))

    def interaction_absence_known(self, identity):
        kind, key = identity[:2]
        context = self.context
        if kind == 'page':
            return 'pages' in context and not any(
                e.get('property') in ('visible', 'current_page') and e.get('key')
                and self.path_depth(key, e['key']) is not None for e in self.errors)
        if kind in ('input', 'choice', 'table', 'document'):
            if 'current_key' not in context or context.get('current_status') == 'unavailable':
                return False
            if kind in ('input', 'choice', 'document'):
                # No editor record after an unknown row-edit mode is not
                # proof that the editor or its dropdown disappeared.
                for table in context.get('tables', []):
                    if (table.get('current_column_key') == key or self.S._table_owner(key) == table.get('key')):
                        if type(table.get('editing')) is not bool:
                            return False
            if kind == 'choice' and any(e.get('key') == key and e.get('property') in ('choices', 'drop_list_open')
                                        for e in self.errors):
                return False
            return True
        if kind.startswith('details_'):
            return 'form_details' in context
        return False

    def interaction_value(self, identity, record, prop):
        """Comparable attribute with explicit availability and relation identity."""
        kind = identity[0]
        value = record.get(prop)
        if kind == 'focus' and record.get('current_status') == 'unavailable':
            return None, False
        if prop not in record:
            # Optional status metadata can be absent in a successfully read
            # record. Missing editor attributes are not observations.
            return (False, None), kind.startswith('details_')
        if prop in RELATIONS:
            if value is None:
                return None, kind == 'focus'
            handle = self.nodes.get(value, {}).get('handle')
            return (value, handle), bool(handle)
        if prop in ('edit_text', 'current_area', 'text') and kind in ('input', 'document', 'choice'):
            return value, isinstance(value, str)
        if prop in ('editing', 'drop_list_open', 'modified'):
            return value, type(value) is bool
        return (True, value), True


def page(records, limit, offset):
    rows, total = [], 0
    for record in records:
        if offset <= total < offset + limit:
            rows.append(record)
        total += 1
    has_more = offset + len(rows) < total
    return rows, dict(total=total, returned=len(rows), offset=offset,
                      has_more=has_more, next_offset=offset+len(rows) if has_more else None)


def unavailable(section):
    raise snapshots.Failure('snapshot_section_unavailable', f'This snapshot did not capture {section}.')


def read(history, section, limit, offset, **args):
    if section == 'summary':
        return dict(ok=True, section=section, **history.summary())
    out = dict(ok=True, snapshot_id=history.id, section=section,
               structural_coverage=history.coverage, coverage_complete=history.coverage_complete)
    slot = section
    if section == 'elements':
        properties = args.get('properties')
        captured = tuple(p for p in observation.ELEMENT_PROPERTIES if p in history.properties)
        if properties is None:
            properties = captured
        if set(properties) - set(captured):
            raise snapshots.Failure('snapshot_property_unavailable', 'The requested element property was not captured.')
        records = history.iter_elements(args.get('node_id'), args.get('depth'), args.get('name'),
                                        args.get('title'), args.get('cls'), args.get('type'), properties)
    elif section in ('tables', 'table_rows'):
        if not history.options['include_tables']:
            unavailable(section)
        if section == 'tables':
            records = (history.table(k) for k in history.tables)
        else:
            key = history.key(args['node_id'])
            if key not in history.tables:
                unavailable('rows for this table')
            out.update(history.table(key))
            records = history.tables[key].get('rows')
            if records is None:
                records = ()
            slot = 'rows'
    elif section == 'interaction':
        if not history.context:
            unavailable(section)
        records = history.interaction_rows()
    else:
        records = (history.historical(e) for e in history.errors)
    out[slot], pagination = page(records, limit, offset)
    return dict(out, **pagination)


def compatible(before, after):
    a, b = before.entry, after.entry
    if a.get('automatic') or b.get('automatic'):
        raise snapshots.Failure('invalid_snapshot', 'Use two fixed snapshots for comparison.')
    if a['owner'] != b['owner']:
        raise snapshots.Failure('snapshot_connection_mismatch', 'The snapshots belong to different connections.')
    if a['generation'] != b['generation']:
        raise snapshots.Failure('snapshot_connection_changed', 'The snapshots belong to different connection generations.')
    if a['key'] != b['key'] or not a.get('handle') or a.get('handle') != b.get('handle'):
        raise snapshots.Failure('snapshot_form_mismatch', 'The snapshots belong to different observed form addresses.')
    def scope(h):
        return ({k: v for k, v in h.spec.items() if k not in ('profile', 'captured_properties', 'sequential', 'details_policy', 'details_schema')}
                if h.spec else None, h.options)
    if scope(before) != scope(after):
        raise snapshots.Failure('snapshot_scope_mismatch', 'The saved observations have different scopes or properties.')


class Comparison:
    def __init__(self, before, after):
        compatible(before, after)
        self.a, self.b = before, after
        self.details_schema_changed = before.details_schema != after.details_schema
        self.details_unavailable = (before.details_schema == after.details_schema == _form_details.NONE
                                    and any(h.context.get('form_details', {}).get('complete') is False
                                            for h in (before, after)))
        self.complete = (before.coverage_complete and after.coverage_complete and before.properties == after.properties
                         and not self.details_schema_changed and not self.details_unavailable)

    def identity(self, key):
        a, b = self.a, self.b
        return dict(before_node_id=a.node(key), after_node_id=b.node(key),
                    **(b.description(key) if key in b.nodes else a.description(key)))

    def elements(self):
        a, b = self.a, self.b
        for key in dict.fromkeys((*b.elements, *a.elements)):
            target = self.identity(key)
            left, right = a.elements.get(key), b.elements.get(key)
            if left is None or right is None:
                if (a.coverage if left is None else b.coverage) != 'verified':
                    yield key, dict(target, kind='unobserved', property='structure', reason='structure_unverified')
                else:
                    yield key, dict(target, kind='added' if left is None else 'removed')
                continue
            if not left.get('handle') or not right.get('handle'):
                yield key, dict(target, kind='identity_unavailable')
                continue
            if left['handle'] != right['handle']:
                yield key, dict(target, kind='replaced')
                continue
            for prop in ('title', 'type', *observation.ELEMENT_PROPERTIES):
                if prop == 'details' and (self.details_schema_changed or self.details_unavailable):
                    yield key, dict(target, property=prop, kind='unobserved', before_status=a.status(key, prop),
                        after_status=b.status(key, prop), reason='details_schema_changed' if self.details_schema_changed else 'property_unavailable')
                    continue
                if prop not in ('title', 'type') and prop not in a.properties and prop not in b.properties:
                    continue
                old, new = a.status(key, prop), b.status(key, prop)
                info = dict(target, property=prop, before_status=old, after_status=new)
                if prop == 'details' and 'partial' in (old, new):
                    # Truncation applies to the choice-list tail only. Other
                    # successfully read details and the common known prefix
                    # can still prove changes.
                    x, y = left.get(prop), right.get(prop)
                    if old in ('read', 'partial') and new in ('read', 'partial') and isinstance(x, dict) and isinstance(y, dict):
                        attrs = dict.fromkeys((*x, *y))
                        for attr in attrs:
                            if attr in ('choice_list', 'choice_list_truncated'):
                                continue
                            if (attr in x) != (attr in y) or x.get(attr) != y.get(attr):
                                yield key, dict(info, kind='changed', property='details.' + attr,
                                                before=x.get(attr), after=y.get(attr),
                                                before_present=attr in x, after_present=attr in y)
                        # A complete side also proves absence beyond its end.
                        # Compare all known entries of a truncated side against
                        # that end; never assume the truncated tail is empty.
                        n = (len(y.get('choice_list', [])) if old == 'read' else
                             len(x.get('choice_list', [])) if new == 'read' else
                             min(len(x.get('choice_list', [])), len(y.get('choice_list', []))))
                        prefix_a, prefix_b = x.get('choice_list', [])[:n], y.get('choice_list', [])[:n]
                        if prefix_a != prefix_b:
                            yield key, dict(info, kind='changed', property='details.choice_list_prefix',
                                            before=prefix_a, after=prefix_b)
                    yield key, dict(info, kind='unobserved', reason='truncated_choice_list')
                elif old == new == 'read':
                    if left.get(prop) != right.get(prop):
                        yield key, dict(info, kind='changed', before=left.get(prop), after=right.get(prop))
                elif new == 'read':
                    yield key, dict(info, kind='observed', after=right.get(prop))
                elif old == 'read' or old in ('error', 'partial', 'not_captured') or new in ('error', 'partial', 'not_captured'):
                    yield key, dict(info, kind='unobserved', reason='property_unavailable',
                                   before=left.get(prop) if old == 'read' else None)

    def table_events(self):
        a, b = self.a, self.b
        for key in dict.fromkeys((*b.tables, *a.tables)):
            target = self.identity(key)
            left, right = a.tables.get(key), b.tables.get(key)
            old = left.get('status') if left else None
            new = right.get('status') if right else None
            info = dict(target, before_status=old, after_status=new)
            if old != new:
                yield key, dict(info, kind='changed', property='status', before=old, after=new)
            if old != 'read' or new != 'read':
                if new == 'read':
                    yield key, dict(info, kind='observed', property='rows', row_count_after=right['row_count'])
                else:
                    yield key, dict(info, kind='not_compared', reason='table_rows_unavailable')
                continue
            if not left.get('handle') or not right.get('handle') or left['handle'] != right['handle']:
                yield key, dict(info, kind='not_compared', reason='table_identity_changed')
                continue
            x, y = left['rows'], right['rows']
            if len(x) != len(y):
                yield key, dict(info, kind='changed', property='row_count', before=len(x), after=len(y))
            for i in range(max(len(x), len(y))):
                previous = x[i] if i < len(x) else {}
                current = y[i] if i < len(y) else {}
                for column in dict.fromkeys((*previous, *current)):
                    if (column in previous) != (column in current) or previous.get(column) != current.get(column):
                        yield key, dict(info, kind='changed', property='cell', row=i+1, column=column,
                                       before=previous.get(column), after=current.get(column),
                                       before_present=column in previous, after_present=column in current)

    def interaction_events(self):
        a, b = self.a, self.b
        left, right = dict(a.interaction_records()), dict(b.interaction_records())
        for identity in dict.fromkeys((*right, *left)):
            if (self.details_schema_changed or self.details_unavailable) and identity[0].startswith('details_'):
                continue
            x, y = left.get(identity), right.get(identity)
            def primary(record):
                return (record.get('key') or record.get('current_key') or record.get('field_key')) if record else None
            def event(kind, attrs, before_known, after_known, **extra):
                def values(history, record, known):
                    if record is None or not known:
                        return None
                    return history.historical({p: record[p] for p in ('key', 'handle', *attrs) if p in record})
                return dict(kind=kind, property=identity[0], attributes=list(attrs),
                            before_node_id=a.node(primary(x)), after_node_id=b.node(primary(y)),
                            before_status='read' if before_known else 'unavailable',
                            after_status='read' if after_known else 'unavailable',
                            before=values(a, x, before_known), after=values(b, y, after_known), **extra)

            attrs = list(dict.fromkeys(p for record in (x or {}, y or {}) for p in record
                                       if p not in ('key', 'handle')))
            if x is None or y is None:
                present, history = (y, b) if x is None else (x, a)
                missing_known = (a if x is None else b).interaction_absence_known(identity)
                known = [p for p in attrs if history.interaction_value(identity, present, p)[1]]
                unknown = [p for p in attrs if p not in known]
                kind = ('added' if x is None else 'removed') if missing_known else ('observed' if x is None else 'unobserved')
                yield identity, event(kind, known, x is not None or missing_known, y is not None or missing_known)
                if unknown:
                    yield identity, event('unobserved', unknown, False, False)
                continue

            # A common record's own address must still identify the same
            # observed object. A relation (focus/page/column) can itself change.
            replaced = False
            if 'key' in x or 'key' in y:
                hx = a.nodes.get(x.get('key'), {}).get('handle')
                hy = b.nodes.get(y.get('key'), {}).get('handle')
                if not hx or not hy:
                    yield identity, event('unobserved', attrs, False, False, reason='identity_unavailable')
                    continue
                replaced = hx != hy
            known = []
            groups = {}
            for prop in attrs:
                old, old_known = a.interaction_value(identity, x, prop)
                new, new_known = b.interaction_value(identity, y, prop)
                if old_known and new_known:
                    if replaced:
                        known.append(prop)
                        continue
                    if old == new:
                        continue
                    kind = 'changed'
                else:
                    kind = 'observed' if new_known else 'unobserved'
                groups.setdefault((kind, old_known, new_known), []).append(prop)
            if replaced:
                yield identity, event('replaced', known, True, True)
            for (kind, old_known, new_known), names in groups.items():
                yield identity, event(kind, names, old_known, new_known)

    @staticmethod
    def uncertain(section, event):
        return event['kind'] in ('identity_unavailable', 'unobserved', 'observed', 'not_compared')

    def events(self, section):
        iterator = {'elements': self.elements, 'tables': self.table_events, 'interaction': self.interaction_events}[section]
        for key, event in iterator():
            yield event

    def result(self, section, limit, offset):
        sections = ['elements']
        if self.a.options['include_tables']:
            sections.append('tables')
        if self.a.context or self.b.context:
            sections.append('interaction')
        counts = {}
        # Count in a single streaming pass per section; retain only the requested page.
        records = []
        total = 0
        complete = self.complete
        for slot in sections:
            counter = Counter()
            for event in self.events(slot):
                kind = event['kind']
                if self.uncertain(slot, event):
                    complete = False
                counter[kind] += 1
                if slot == section:
                    if offset <= total < offset + limit:
                        records.append(event)
                    total += 1
            counts[slot] = dict(counter)
        out = dict(ok=True, snapshot_id=self.a.id, other_snapshot_id=self.b.id, section=section,
                   baseline_complete=self.a.complete, complete=self.b.complete, comparison_complete=complete)
        if section == 'summary':
            return dict(out, before=self.a.summary(), after=self.b.summary(), counts=counts)
        if section not in sections:
            unavailable(section)
        has_more = offset + len(records) < total
        return dict(out, **{section: records}, total=total, returned=len(records), offset=offset,
                    has_more=has_more, next_offset=offset+len(records) if has_more else None)

    def live(self):
        """Represent the same events using live addresses on the current side only."""
        a, b = self.a, self.b
        result = dict(changes=[], observed=[], unobserved=[], added=[], removed=[],
                      interaction_changes=[], baseline_complete=a.complete, complete=b.complete,
                      comparison_complete=self.complete, errors=b.errors,
                      observation=b.summary()['observation'])

        def target(key):
            item = b.nodes.get(key, {})
            return {k: item.get(k) for k in ('key', 'handle', 'name', 'title') if k in item}

        for key, event in self.elements():
            kind = event['kind']
            if self.uncertain('elements', event):
                result['comparison_complete'] = False
            if kind in ('removed', 'replaced'):
                result['removed'].append(dict(a.description(key), before_node_id=a.node(key)))
            if kind in ('added', 'replaced'):
                result['added'].append({p: v for p, v in b.elements[key].items() if p != '_status'})
            if kind in ('changed', 'observed', 'unobserved', 'identity_unavailable'):
                info = {k: v for k, v in event.items() if k not in ('kind', 'after_node_id', *STRUCTURE)}
                if kind == 'observed':
                    info['value'] = info.pop('after')
                if kind == 'identity_unavailable':
                    info.update(property='identity', reason='identity_unavailable')
                slot = {'changed': 'changes', 'observed': 'observed'}.get(kind, 'unobserved')
                result[slot].append(dict(target(key), **info))
        if a.options['include_tables']:
            changes = {}
            for key, event in self.table_events():
                if self.uncertain('tables', event):
                    result['comparison_complete'] = False
                previous, current = a.tables.get(key, {}), b.tables.get(key, {})
                item = changes.setdefault(key, dict(target(key), before_node_id=a.node(key),
                    status='changed', row_count_before=previous.get('row_count'),
                    row_count_after=current.get('row_count'), cells=[], rows=None))
                if event['kind'] == 'not_compared':
                    item.update(status='not_compared', reason=event['reason'])
                elif event['kind'] == 'observed':
                    item.update(status='observed', rows=current.get('rows'))
                elif event.get('property') == 'cell':
                    item['cells'].append({p: event[p] for p in ('row', 'column', 'before', 'after',
                                                               'before_present', 'after_present')})
            result.update(table_changes=list(changes.values()), tables=tables.summary(b.tables))
        current_records = dict(b.interaction_records())
        for identity, event in self.interaction_events():
            if self.uncertain('interaction', event):
                result['comparison_complete'] = False
            event.pop('after_node_id')
            record = current_records.get(identity)
            if record is not None and event.get('after_status') == 'read':
                key = record.get('key') or record.get('current_key') or record.get('field_key')
                if key in b.nodes and b.nodes[key].get('handle'):
                    event.update(target(key))
                attrs = set(event.get('attributes', ()))
                values = {k: v for k, v in record.items() if k in attrs and k not in ('key', 'handle', *RELATIONS)}
                for rel in RELATIONS:
                    if rel in record and rel in attrs:
                        related = b.nodes.get(record[rel], {})
                        event[rel] = related.get('key') if related.get('handle') else None
                        event[rel[:-3] + 'handle'] = related.get('handle')
                event['after'] = values
            result['interaction_changes'].append(event)
        return result


def run(S, action, **arguments):
    try:
        invalid = observation.public_error(action, arguments)
        if invalid:
            return invalid
        arguments = {k: v for k, v in arguments.items() if v is not None}
        owner, _, _ = snapshots.identity(S)
        store = S._snapshot_storage()
        sid = arguments.pop('snapshot_id')
        section = arguments.pop('section', 'elements')
        limit, offset = arguments.pop('limit', 100), arguments.pop('offset', 0)
        other_sid = arguments.pop('other_snapshot_id', None)
        with store.lock:
            entry = store.get(sid, owner)
            other = store.get(other_sid, owner) if action == 'compare_snapshots' else None
        history = History(S, entry)
        if other is None:
            result = read(history, section, limit, offset, **arguments)
        else:
            result = Comparison(history, History(S, other)).result(section, limit, offset)
        for saved in (entry, other):
            if saved:
                try:
                    store.get(saved['snapshot_id'], owner, touch=True)
                except snapshots.Failure:
                    pass
        return result
    except snapshots.Failure as exc:
        return dict(ok=False, code=exc.code, error=str(exc), **exc.details)
