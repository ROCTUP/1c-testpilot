"""Extended standard list settings, with explicit ownership and ordered writes."""
from contextlib import contextmanager
import hashlib
import json
import uuid

import _field_batches as B
import _list_settings as L
import _selection_proof as P
import _list_filter_dates as Dates
from _list_settings_tree import View, Tree, hierarchy, parent_ordinal, raw_sequence, counts, HARD_LIMIT
from _list_ui import UI, Frame, budget, safe, fail, same, error, check
import tc1c


PREFIX = 'КомпоновщикНастроекПользовательскиеНастройки'
SUFFIXES = dict(filters='Отбор', orders='Порядок', grouping='Группировка',
                conditional_appearance='УсловноеОформление')
FILTER_COLUMNS = dict(field='ЛевоеЗначение', comparison='ВидСравнения', value='ПравоеЗначение',
                      enabled='Использование', group_type='ТипГруппы', caption='Представление')
SUMMARY_COLUMNS = dict(enabled='Использование', presentation='Представление', appearance='Оформление',
                       condition='Отбор', fields='Поля', scope='ОбластьИспользования')
COLUMNS = {
    'filters': FILTER_COLUMNS,
    'orders': dict(field='Поле', direction='ТипУпорядочивания', enabled='Использование'),
    'grouping': dict(field='ПоляГруппировки', enabled='Использование'),
    'conditional_appearance': SUMMARY_COLUMNS,
    'fields': dict(field='Поле', enabled='Использование'),
    'available': dict(field='Заголовок'),
    'parameters': dict(title='Параметр', value='Значение', enabled='Использование'),
}
GROUP_NAMES = {'and': ('Группа И', 'AND group'), 'or': ('Группа Или', 'OR group'), 'not': ('Группа Не', 'NOT group')}
DIRECTIONS = {'asc': ('По возрастанию', 'Ascending'), 'desc': ('По убыванию', 'Descending')}


def view_for(frame, name, role, *, limit=HARD_LIMIT):
    table = frame.one(name, 'Table')
    cols = {k: frame.one(name + suffix, 'EditField') for k, suffix in COLUMNS[role].items()}
    if role == 'filters':
        optional = [o for o in frame.objects if o.get('name') == name+'Дата' and o.get('class') == 'EditField'
                    and frame.ui.S._table_owner(o['key']) == table['key']]
        if len(optional) == 1 and optional[0].get('handle') and optional[0].get('title') and optional[0]['title'] not in {o.get('title') for o in cols.values()}:
            cols['date'] = optional[0]
    return View(frame, table, cols, tree=role in ('available', 'filters'),
                empty=role in ('orders', 'grouping', 'conditional_appearance', 'fields'), limit=limit,
                project_date=role == 'filters')


def values(rows):
    return [dict(r.values) for r in rows]


def filter_witness(tree, rows):
    return [dict(row=r.raw, parent_id=n['parent_id']) for n, r in zip(tree, rows)]


def unique_index(rows, predicate, code='ambiguous_settings_row'):
    indexes = [i for i, row in enumerate(rows) if predicate(row)]
    if len(indexes) != 1:
        fail(code, 'The settings row is missing or ambiguous.')
    return indexes[0]


def check_limit(rows, limit):
    if len(rows) > limit:
        fail('list_settings_limit', f'The requested settings exceed max_rows={limit}.')


def group_name(group):
    return GROUP_NAMES[group]


class Editor:
    def __init__(self, S, c, key, handle, limit):
        self.S, self.c, self.limit = S, c, limit
        self.ui = UI(S, c, key, handle)
        self.frame = None
        self.opened = False
        self.completed = []
        self.applied = False
        self.record_witness = None
        self.resolved_paths = {}
        self.tree_restored = None
        self.hierarchy_incomplete = False
        self.expected_rule_details = None
        self.date_checks = {}

    def open(self, action):
        ui, S, c = self.ui, self.S, self.c
        ui.stage = 'open_settings'
        remembered = getattr(c, '_list_settings_editor', None)
        if remembered:
            roots = ui.windows()
            key = remembered['window']
            forms = B.strict_children(S, c, key) if key in roots else []
            old = next((o for o in forms if o['key'] == remembered['form']['key']), None)
            if old is not None and not same(old, remembered['form']):
                fail('list_settings_changed', 'The remembered settings form instance changed.')
            if old is not None:
                if remembered['target'] != P.address(ui.target):
                    fail('list_settings_busy', 'Settings for another table are already open.')
                self.frame = ui.frame = Frame(ui, roots[key], old, [])
                child = remembered.get('child')
                if child and same(roots.get(child['key']), child):
                    ui.child = Frame(ui, child, None, [])
                if action == 'set_list_settings':
                    fail('list_settings_pending_changes', 'Finish or cancel the existing settings editor before another write.')
                if ui.active() != key:
                    fail('list_settings_child_open', 'An editor is still open. Finish or cancel it explicitly.')
                if old.get('form_name') != 'DynamicListSettings':
                    fail('list_settings_unavailable', 'The remembered editor is not a standard list settings form.')
                self.frame.refresh()
                B.ensure_pending(S, c, None)
                B.ensure_area_pending(S, c, old['key'])
                P.ensure_clean_form(S, c, old)
                # Read/reset of the same remembered editor is permitted. Do
                # not activate the source while the settings are still open.
                target = ui.live(ui.target)
                owner = B.owner(S, target['key'])
                win = S._collection_parent(owner)
                if win not in roots:
                    fail('form_unavailable', 'The source list window disappeared.')
                form = next((o for o in B.strict_children(S, c, win) if o['key'] == owner), None)
                if not form:
                    fail('form_unavailable', 'The source list form disappeared.')
                ui.source = Frame(ui, roots[win], form, [])
                ui.target = target
                return
            c._list_settings_editor = None
        parent = ui.source_frame()
        button = ui.command('settings')
        self.frame = ui.frame = ui.open_dialog(parent, lambda: parent.call('click', button),
            ('DynamicListSettings',), (('ФормаЗакончитьРедактирование', 'Button'),
                                      ('ФормаОтменитьРедактирование', 'Button')))
        ui.child = None
        self.opened = True
        c._list_settings_editor = dict(target=P.address(ui.target), form=self.frame.form, window=self.frame.window['key'])

    def section_name(self, section, required=True):
        suffix = SUFFIXES[section]
        tables = [o for o in self.frame.objects if o.get('class') == 'Table' and
                  (o.get('name') or '').startswith(PREFIX) and o['name'].endswith(suffix)]
        if not tables and not required:
            return None
        if len(tables) != 1:
            fail('list_settings_section_unavailable', f'The standard {section} section is missing or ambiguous.')
        return tables[0]['name'], tables[0]['name'][:-len(suffix)]

    def sections(self):
        self.frame.refresh()
        return [s for s in L.ALL_SECTIONS if self.section_name(s, False) is not None]

    def section(self, section):
        self.frame.refresh()
        name, prefix = self.section_name(section)
        self.frame.activate(self.frame.one(prefix, 'Group'))
        self.frame.refresh()
        view = view_for(self.frame, name, section)
        view.prepare()
        return view, prefix

    def field_view(self, section):
        _, prefix = self.section(section)
        name = prefix + 'ДоступныеПоляТаблица'
        return view_for(self.frame, name, 'available'), self.frame.one(prefix+'ДоступныеПоляВыбрать', 'Button')

    def finish_row(self, view):
        mode = self.S._cell_flag(self.c, self.S.G.CURRENT_MODE_IS_EDIT, **P.address(view.table))
        if mode is True:
            self.ui.call('end_edit_row', view.table)
        elif mode is not False:
            fail('list_settings_unreadable', 'The settings row edit mode is unknown.')
        view.guard()

    def column_focus(self, view, column, *, editing=None):
        view.frame.activate(column)
        current = self.ui.call('get_current_item', view.table).get('item', [])
        if len(current) != 1 or not same(current[0], column):
            fail('list_settings_changed', 'The requested settings column did not become current.')
        mode = self.S._cell_flag(self.c, self.S.G.CURRENT_MODE_IS_EDIT, **P.address(view.table))
        if type(mode) is not bool or editing is not None and mode is not editing:
            fail('row_edit_pending', 'The expected settings row edit mode changed.')
        return mode

    def assert_selected(self, view, row):
        selected = P.collection(self.S, self.c, view.table, exact_receiver=True)
        if selected != [row.raw]:
            fail('list_settings_changed', 'The expected settings row changed during editor activation.')

    def assert_ordinal(self, view, rows, index, column):
        self.assert_selected(view, rows[index])
        if sum(r.raw == rows[index].raw for r in rows) > 1:
            actual, current, prefix = self.actual_ordinal(view)
            if actual != index or current != rows[index] or prefix != counts(rows[:index+1]):
                fail('list_settings_changed', 'The exact duplicate row changed during column activation.')
            view.position(rows, index)
        current = self.ui.call('get_current_item', view.table).get('item', [])
        if len(current) != 1 or not same(current[0], column):
            fail('list_settings_changed', 'The verified settings column is no longer current.')

    def begin_simple_edit(self, view, column, row):
        mode = self.column_focus(view, column)
        self.assert_selected(view, row)
        if not mode:
            self.ui.call('change_row', view.table)
        self.column_focus(view, column, editing=True)
        self.assert_selected(view, row)

    def start_in_editor(self, view, column, row):
        """Never use the generic start_choosing's auto-ChangeRow fallback."""
        self.column_focus(view, column, editing=True)
        self.S._cell_ready(self.c, column['key'], column['handle'])
        view.frame.guard()
        current = self.ui.call('get_current_item', view.table).get('item', [])
        if len(current) != 1 or not same(current[0], column) or self.S._cell_flag(
                self.c, self.S.G.CURRENT_MODE_IS_EDIT, **P.address(view.table)) is not True:
            fail('row_edit_pending', 'The existing native row editor is no longer active.')
        self.assert_selected(view, row)
        for kind in ('action', 'commit'):
            check(self.c)
            r = self.c.send_cmd(self.S.G.START_CHOOSING, **P.address(column), kind=kind, middle=b'')
            B.require_result(r)

    def choice(self, view, name, variants):
        column = view.columns[name]
        before = view.cell(column)
        if before in variants:
            return before
        selected = view.selected()
        if len(selected) != 1:
            fail('list_settings_changed', 'The choice does not address a single current row.')
        self.begin_simple_edit(view, column, view.current(selected[0]))
        view.frame.call('open_drop_list', column)
        choices = P.collection(self.S, self.c, column, choices=True, exact_receiver=True)
        actual = [r['text'] for r in choices if r['text'] in variants]
        if len(actual) != 1:
            view.frame.call('close_drop_list', column)
            fail('list_settings_choice_unavailable', 'The settings field has no unique requested option.',
                 available_choices=[r['text'] for r in choices])
        index = [r['text'] for r in choices].index(actual[0])
        if P.collection(self.S, self.c, column, choices=True, exact_receiver=True) != choices:
            fail('list_settings_changed', 'The available settings choices changed before selection.')
        self.ui.mutate(lambda: view.frame.call('choose_from_drop_list', column, value=index))
        self.finish_row(view)
        if view.cell(column) != actual[0]:
            fail('list_settings_value_unconfirmed', 'The selected settings option was not confirmed.')
        return actual[0]

    def text(self, view, name, value):
        col = view.columns[name]
        result = self.ui.mutate(lambda: self.ui.call('set_row_values', view.table, cells=[{'column': col['name'], 'text': value}]))
        if result.get('final_verified') is not True:
            fail('list_settings_value_unconfirmed', 'The settings text was not confirmed.', cause=result)
        self.finish_row(view)
        readback = view.cell(col)
        if readback != value and not (readback is None and value == ''):
            fail('list_settings_value_unconfirmed', 'The settings text readback disagrees.', actual=readback)

    def enabled(self, view, value):
        column = view.columns['enabled']
        self.column_focus(view, column)
        self.ui.mutate(lambda: B.require_result(B.apply_checkbox(self.S, self.c, dict(column, checked=value))))
        self.finish_row(view)
        if B.checkbox_state(view.cell(column)) is not value:
            fail('list_settings_value_unconfirmed', 'The settings enabled flag was not confirmed.')

    def edit_at(self, view, rows, index, operation, *, stable=()):
        """Re-establish the intended occurrence between individual row edits."""
        view.position(rows, index)
        operation()
        after = view.read()
        if (len(after) != len(rows) or raw_sequence(after[:index]+after[index+1:]) !=
                raw_sequence(rows[:index]+rows[index+1:]) or any(
                    after[index].values[k] != rows[index].values[k] for k in stable)):
            fail('list_settings_changed', 'A row edit changed a different settings occurrence.')
        return after

    def actual_ordinal(self, view):
        """A newly created current row, identified by its reverse range."""
        view.prepare()
        selected = view.selected()
        if not selected:
            # A read of a known, nonempty key cell must precede unqualified
            # navigation if the native add cleared the selection.
            if not any(view.cell(col) is not None for col in view.columns.values()):
                fail('list_settings_changed', 'The newly added row is not current.')
        view.move('goto_row')
        selected = view.selected()
        if len(selected) != 1:
            fail('list_settings_changed', 'The newly added row could not be isolated.')
        row = view.current(selected[0])
        if view.mode == 'single':
            prefix = view.single_walk(row, 'goto_previous_row')
            return len(prefix)-1, row, counts(prefix)
        view.move('goto_first_row', toggle_selection=True)
        prefix = view.selected()
        if not prefix or P.multiset(selected) - P.multiset(prefix):
            fail('list_settings_changed', 'The newly added row ordinal is unknown.')
        return len(prefix)-1, row, P.multiset(prefix)

    def observe_edit(self, view, rows, index):
        """Refresh one edited row with its actual ordinal and exact prefix.

        Especially for the fixed parameter table, a full independent scan
        after every property is unnecessary. The next position checks its
        prefix before editing, and the caller must confirm the entire final
        range once. No other occurrence's values are accepted as new state.
        """
        actual, row, prefix = self.actual_ordinal(view)
        expected = rows[:index]+[row]+rows[index+1:]
        if actual != index or prefix != counts(expected[:index+1]):
            fail('list_settings_changed', 'The edited settings row or its prefix changed.')
        return expected

    def field_path(self, available, entry, *, choose=None):
        tree = Tree(available)
        opened = []
        try:
            tree.normalize()
            identity = (available.table['name'], id(entry))
            witnessed = self.resolved_paths.get(identity)
            path = entry.field_path
            if path is not None:
                locator, components = tree.resolve(path)
            else:
                found = []
                # The legacy field caption addresses the originally visible
                # rows, not a recursive first match anywhere in metadata.
                stack = [(tree.roots, (), ())]
                while stack:
                    nodes, path, loc = stack.pop()
                    for i, node in enumerate(nodes):
                        label = node.row.values['field']
                        branch, pos = (*path, label), (*loc, i)
                        if label == entry.field:
                            found.append((pos, branch))
                        stack.append((node.children, branch, pos))
                if len(found) != 1:
                    fail('list_settings_field_unavailable', 'The exact visible field caption is missing or ambiguous.', field=entry.field)
                locator, components = found[0]
            if choose is not None:
                if witnessed is None or tuple(components) != witnessed:
                    fail('list_settings_changed', 'The available field path changed after preflight.')
                _, opened = tree.select(locator, components)
                choose()
            else:
                self.resolved_paths[identity] = tuple(components)
            return '.'.join(components)
        finally:
            if tree.valid and safe(self.c):
                for p in reversed(opened):
                    tree.collapse_at(p)
                # Each expansion/collapse already proves the complete
                # resulting visible sequence. Without a selection callback
                # there was no intervening setting mutation to reread.
                tree.restore(verify=choose is not None and not opened and bool(tree.original_collapses))

    def fields(self, section, depth=None, root_path=None):
        if section in ('conditional_filters', 'conditional_fields'):
            from _list_appearance import Appearance
            return Appearance(self).available_fields(section, depth, root_path)
        available, _ = self.field_view(section)
        return self.catalogue(available, depth, root_path)

    def catalogue(self, available, depth, root_path):
        if depth is None and root_path is None:
            rows = available.read()
            check_limit(rows, self.limit)
            return dict(fields=values(rows), scope='visible_available_fields')
        self.tree_restored = False
        tree = Tree(available)
        try:
            tree.normalize()
            result = tree.catalogue(depth or 1, self.limit, root_path)
        finally:
            if tree.valid and safe(self.c):
                tree.restore()
                self.tree_restored = tree.restored
        if not self.tree_restored:
            fail('tree_restore_failed', 'The original available-field tree could not be restored.')
        result['tree_restored'] = self.tree_restored
        return result

    def filter_state(self, view, *, expanded=False):
        if not expanded:
            self.tree_restored = False
        try:
            result = hierarchy(view, limit=self.limit, keep_expanded=expanded)
            if not view.hierarchy_complete:
                self.hierarchy_incomplete = True
            return result
        finally:
            if not expanded:
                self.tree_restored = getattr(view, 'tree_restored', False)

    def read_section(self, section, *, hierarchy_rows=False, raw=False, public_out=None):
        view, _ = self.section(section)
        if section == 'filters':
            tree, rows = self.filter_state(view)
            public = tree if hierarchy_rows else values(rows)
            if public_out is not None:
                public_out[section] = public
            if raw:
                if not view.hierarchy_complete:
                    fail('list_settings_unreadable', 'An unknown filter node prevents verification of the settings.')
                return filter_witness(tree, rows)
            return public
        rows = view.read()
        check_limit(rows, self.limit)
        public = [dict(index=i, **r.values) for i, r in enumerate(rows)] if section == 'conditional_appearance' else values(rows)
        if public_out is not None:
            public_out[section] = public
        return raw_sequence(rows) if raw else public

    def read_sections(self, sections, hierarchy_rows=False, details=False, rule_index=None, *, raw=False, public_out=None):
        result = {}
        for section in sections:
            self.ui.stage = 'read_'+section
            if section == 'conditional_appearance' and details:
                from _list_appearance import Appearance
                result.update(Appearance(self).read(rule_index))
                if result.get('code'):
                    break
            else:
                result[section] = self.read_section(section, hierarchy_rows=hierarchy_rows, raw=raw, public_out=public_out)
            if section == 'filters':
                result['filter_layout'] = 'hierarchy_rows' if hierarchy_rows else 'expanded_tree_rows'
                if public_out is not None:
                    public_out['filter_layout'] = result['filter_layout']
        return result

    def preflight(self, view, entries):
        stack = list(reversed(entries))
        resolved = {}
        while stack:
            item = stack.pop()
            if isinstance(item, L.FilterGroup):
                stack.extend(reversed(item.conditions))
            else:
                spec = (item.field, tuple(item.field_path) if isinstance(item.field_path, list) else item.field_path)
                if spec not in resolved:
                    self.field_path(view, item)
                    resolved[spec] = self.resolved_paths[view.table['name'], id(item)]
                else:
                    self.resolved_paths[view.table['name'], id(item)] = resolved[spec]

    def preflight_section(self, section, entries):
        view, _ = self.field_view(section)
        self.preflight(view, entries)

    def delete_flat(self, view, section=None, rows=None):
        rows = view.read() if rows is None else rows
        check_limit(rows, self.limit)
        index = 0
        while rows:
            view.position(rows, 0)
            self.ui.mutate(lambda: self.ui.call('delete_rows', view.table, scope='current'))
            after = view.read()
            if raw_sequence(after) != raw_sequence(rows[1:]):
                fail('list_settings_delete_failed', 'Deleting a settings row changed another row or its order.')
            if section:
                self.completed.append(dict(section=section, operation='delete', index=index, row=rows[0].values))
            index += 1
            rows = after
        return rows

    def clear_filters(self, view, section=None, state=None):
        tree, rows = self.filter_state(view, expanded=True) if state is None else state
        index = 0
        while len(rows) > 1:
            if tree[1]['parent_id'] != 0:
                fail('list_settings_unreadable', 'The first filter child is not under the root.')
            end = next((i for i in range(2, len(tree)) if tree[i]['parent_id'] == 0), len(tree))
            view.position(rows, 1)
            self.ui.mutate(lambda: self.ui.call('delete_rows', view.table, scope='current'))
            new_tree, after = self.filter_state(view, expanded=True)
            expected_parents = [None]+[node['parent_id']-(end-1) if node['parent_id'] >= end else node['parent_id']
                                       for node in tree[end:]]
            if raw_sequence(after) != raw_sequence(rows[:1]+rows[end:]) or [n['parent_id'] for n in new_tree] != expected_parents:
                fail('list_settings_delete_failed', 'Removing the filter child changed another branch.')
            if section:
                self.completed.append(dict(section=section, operation='delete', index=index, row=rows[1].values,
                                           removed_nodes=end-1))
            index += 1
            tree, rows = new_tree, after
        return tree, rows

    def add_flat(self, view, available, button, entry, role, before=None):
        before = view.read() if before is None else before
        check_limit(before, self.limit)
        if before:
            view.position(before, len(before)-1)
        def choose():
            self.ui.mutate(lambda: available.frame.call('click', button))
            self.finish_row(view)
        path = self.field_path(available, entry, choose=choose)
        index, new, prefix = self.actual_ordinal(view)
        after = view.read()
        if (len(after) != len(before)+1 or index >= len(after) or after[index] != new or
                P.multiset(raw_sequence(after[:index+1])) != prefix or
                raw_sequence(after[:index]+after[index+1:]) != raw_sequence(before) or new.values['field'] != path):
            fail('list_settings_add_failed', 'The expected field was not added as one new settings row.')
        if index != len(before):
            fail('list_settings_changed', 'The platform inserted the field outside the requested append position.')
        if role == 'orders' and after[index].values['direction'] not in DIRECTIONS[entry.direction]:
            after = self.edit_at(view, after, index, lambda: self.choice(view, 'direction', DIRECTIONS[entry.direction]), stable=('field',))
        if B.checkbox_state(after[index].values['enabled']) is not entry.enabled:
            after = self.edit_at(view, after, index, lambda: self.enabled(view, entry.enabled),
                                 stable=('field', 'direction') if role == 'orders' else ('field',))
        final = after
        if (len(final) != len(after) or raw_sequence(final[:index]) != raw_sequence(before) or
                final[index].values['field'] != path or B.checkbox_state(final[index].values['enabled']) is not entry.enabled or
                role == 'orders' and final[index].values['direction'] not in DIRECTIONS[entry.direction]):
            fail('list_settings_value_unconfirmed', 'The new settings row or preexisting settings changed.')
        return final[index].values, final

    @staticmethod
    def tree_parent(nodes, locator):
        parent = 0
        for position in locator:
            children = [i for i, row in enumerate(nodes) if row['parent_id'] == parent]
            if position >= len(children):
                fail('list_settings_changed', 'The expected filter parent changed.')
            parent = children[position]
        return parent

    def add_filter(self, view, available, button, entry, parent_locator, state, *, date_owner=None):
        tree, before = state
        parent = self.tree_parent(tree, parent_locator)
        count = sum(r['parent_id'] == parent for r in tree)
        # Re-prove the targeted branch before changing it. Other parent
        # links are checked once again in the independent final full scan.
        p = parent
        while p:
            actual = parent_ordinal(view, before, p)
            if actual != tree[p]['parent_id']:
                fail('list_settings_changed', 'The requested filter branch changed.')
            p = actual
        view.position(before, parent)
        if isinstance(entry, L.FilterGroup):
            command = view.frame.one(view.table['name']+'ДобавитьГруппуЭлементовОтбора', 'Button')
            path = None
            self.ui.mutate(lambda: view.frame.call('click', command))
            self.finish_row(view)
        else:
            def choose():
                self.ui.mutate(lambda: view.frame.call('click', button))
                self.finish_row(view)
            path = self.field_path(available, entry, choose=choose)
        at, new, prefix = self.actual_ordinal(view)
        after = view.read()
        expected_at = parent+1
        while expected_at < len(tree) and tree[expected_at]['depth'] > tree[parent]['depth']:
            expected_at += 1
        if (len(after) != len(before)+1 or at >= len(after) or after[at].raw != new.raw or
                P.multiset(raw_sequence(after[:at+1])) != prefix or
                raw_sequence(after[:at]+after[at+1:]) != raw_sequence(before) or
                at != expected_at or parent_ordinal(view, after, at) != parent):
            fail('list_settings_add_failed', 'The new filter node could not be bound to the requested parent.')
        new_tree = [dict(n, id=n['id']+(n['id'] >= at),
                         parent_id=None if n['parent_id'] is None else n['parent_id']+(n['parent_id'] >= at))
                    for n in tree]
        new_tree.insert(at, dict(after[at].values, id=at, parent_id=parent, depth=tree[parent]['depth']+1))
        if isinstance(entry, L.FilterGroup):
            if not new.values['group_type']:
                fail('list_settings_add_failed', 'The added row is not a filter group.')
            if after[at].values['group_type'] not in GROUP_NAMES[entry.group]:
                after = self.edit_at(view, after, at, lambda: self.choice(view, 'group_type', GROUP_NAMES[entry.group]), stable=('field',))
        else:
            if new.values['field'] != path or new.values['group_type']:
                fail('list_settings_add_failed', 'The added row is not the requested filter field.')
            if after[at].values['comparison'] not in L.COMPARISONS[entry.comparison]:
                after = self.edit_at(view, after, at, lambda: self.choice(view, 'comparison', L.COMPARISONS[entry.comparison]), stable=('field','group_type'))
            date_result = None
            if entry.date is not None:
                def write_date():
                    nonlocal date_result
                    date_result = Dates.write(self, view, entry.date)
                after = self.edit_at(view, after, at, write_date, stable=('field','comparison','group_type'))
            elif entry.comparison not in ('filled', 'not_filled') and after[at].values['value'] != entry.value:
                after = self.edit_at(view, after, at, lambda: self.text(view, 'value', entry.value), stable=('field','comparison','group_type'))
        # Adding children to a disabled group can implicitly change its use
        # flag. Construct the subtree first, then set the group's final flag.
        initial_enabled = True if isinstance(entry, L.FilterGroup) else entry.enabled
        if B.checkbox_state(after[at].values['enabled']) is not initial_enabled:
            stable = ('field','comparison','group_type','value')
            if not isinstance(entry, L.FilterGroup) and entry.date is not None:
                stable += ('date',)
            after = self.edit_at(view, after, at, lambda: self.enabled(view, initial_enabled), stable=stable)
        if not isinstance(entry, L.FilterGroup) and entry.date is not None:
            requested,mask,custom=date_result
            actual=after[at].values.get('date')
            proof=Dates.display_proof(mask,actual,requested)
            if not actual or after[at].values['value']!=custom or proof is False:
                fail('list_settings_date_unconfirmed','The final filter row does not contain the requested date.')
            if proof is not True:
                view.position(after, at)
                Dates.verify_committed(self, view, *date_result)
                verified = view.read()
                if raw_sequence(verified) != raw_sequence(after):
                    fail('list_settings_changed', 'The verified date row or another filter changed.')
                after = verified
        final = after
        new_tree[at].update(final[at].values)
        if (raw_sequence(final[:at]+final[at+1:]) != raw_sequence(before) or
                B.checkbox_state(final[at].values['enabled']) is not initial_enabled):
            fail('list_settings_value_unconfirmed', 'The added filter or an existing node changed unexpectedly.')
        if isinstance(entry, L.FilterGroup):
            if final[at].values['group_type'] not in GROUP_NAMES[entry.group]:
                fail('list_settings_value_unconfirmed', 'The requested logical group type was not confirmed.')
            child_parent = (*parent_locator, count)
            complete_tree, complete_rows = new_tree, final
            for child in entry.conditions:
                _, complete_tree, complete_rows = self.add_filter(view, available, button, child, child_parent,
                                                                  (complete_tree, complete_rows),date_owner=date_owner)
            group_index = self.tree_parent(complete_tree, child_parent)
            if B.checkbox_state(complete_rows[group_index].values['enabled']) is not entry.enabled:
                view.position(complete_rows, group_index)
                self.enabled(view, entry.enabled)
                checked_rows = view.read()
                if len(checked_rows) != len(complete_rows):
                    checked_tree, checked_rows = self.filter_state(view, expanded=True)
                    if [r['parent_id'] for r in checked_tree] != [r['parent_id'] for r in complete_tree]:
                        fail('list_settings_changed', 'The filter hierarchy changed when setting the group flag.')
                if (len(checked_rows) != len(complete_rows) or
                        raw_sequence(checked_rows[:group_index]+checked_rows[group_index+1:]) !=
                        raw_sequence(complete_rows[:group_index]+complete_rows[group_index+1:]) or
                        any(checked_rows[group_index].values[k] != complete_rows[group_index].values[k]
                            for k in complete_rows[group_index].values if k != 'enabled') or
                        B.checkbox_state(checked_rows[group_index].values['enabled']) is not entry.enabled):
                    fail('list_settings_value_unconfirmed', 'The final group flag or its children changed unexpectedly.')
                complete_rows = checked_rows
                complete_tree[group_index].update(complete_rows[group_index].values)
            return complete_rows[group_index].values, complete_tree, complete_rows
        elif (final[at].values['field'] != path or final[at].values['comparison'] not in L.COMPARISONS[entry.comparison] or
              entry.date is not None and (final[at].values['value'] != date_result[2] or not final[at].values.get('date')) or
              entry.date is None and entry.comparison not in ('filled', 'not_filled') and
              final[at].values['value'] != entry.value and
              not (final[at].values['value'] is None and entry.value == '')):
            fail('list_settings_value_unconfirmed', 'The requested filter field or comparison was not confirmed.')
        if entry.date is not None and proof is not True:
            # Raw displayed equality alone cannot prove hidden time after
            # applying a rule or the entire standard settings form.
            self.date_checks.setdefault(date_owner,{})[(*parent_locator,count)]=(dict(final[at].raw),date_result)
        return final[at].values, new_tree, final

    def verify_saved_dates(self,view,owner=None):
        checks=self.date_checks.get(owner)
        if not checks:
            return
        tree,rows=self.filter_state(view,expanded=True)
        before=raw_sequence(rows)
        for locator,(raw,typed) in checks.items():
            index=self.tree_parent(tree,locator)
            if rows[index].raw!=raw:
                fail('list_settings_date_unconfirmed','The saved date condition or its original parent changed.')
            view.position(rows,index)
            Dates.verify_committed(self,view,*typed)
            observed=view.read()
            if raw_sequence(observed)!=before:
                fail('list_settings_changed','The saved settings changed during the date readback.')
            rows=observed

    def write_filters(self, view, available, button, entries, *, replace=False, completed=False, baseline=None,date_owner=None):
        tree, rows = self.filter_state(view, expanded=True)
        if baseline is not None and filter_witness(tree, rows) != baseline:
            fail('list_settings_changed', 'The filter section changed before its write.')
        if replace:
            tree, rows = self.clear_filters(view, 'filters' if completed else None, (tree, rows))
            self.date_checks.pop(date_owner,None)
        for i, entry in enumerate(entries):
            self.ui.stage = 'write_filters' if completed else self.ui.stage
            row, tree, rows = self.add_filter(view, available, button, entry, (), (tree, rows),date_owner=date_owner)
            if completed:
                self.completed.append(dict(section='filters', index=i, row=row))
        observed, after = self.filter_state(view, expanded=True)
        if observed != tree or raw_sequence(after) != raw_sequence(rows):
            fail('list_settings_value_unconfirmed', 'The final filter hierarchy disagrees with the requested edits.')
        return filter_witness(observed, after)

    def write_section(self, section, entries, replace, baseline):
        view, prefix = self.section(section)
        available = view_for(self.frame, prefix+'ДоступныеПоляТаблица', 'available')
        button = self.frame.one(prefix+'ДоступныеПоляВыбрать', 'Button')
        if section == 'filters':
            if replace:
                self.ui.stage = 'clear_filters'
            return self.write_filters(view, available, button, entries, replace=replace, completed=True, baseline=baseline)
        rows = view.read()
        if raw_sequence(rows) != baseline:
            fail('list_settings_changed', 'The settings section changed before its write.')
        if replace:
            self.ui.stage = 'clear_'+section
            rows = self.delete_flat(view, section, rows)
        for i, entry in enumerate(entries):
            self.ui.stage = 'write_'+section
            row, rows = self.add_flat(view, available, button, entry, section, rows)
            self.completed.append(dict(section=section, index=i, row=row))
        return raw_sequence(rows)

    def close(self, apply=False):
        self.ui.stage = 'apply' if apply else 'close_settings'
        button = 'ФормаЗакончитьРедактирование' if apply else 'ФормаОтменитьРедактирование'
        self.frame.refresh()
        control = self.frame.one(button, 'Button')
        def sent(client, guid, key, kind):
            if apply and client is self.c and key == control['key'] and guid == self.S.G.CLICK and kind == 'action':
                self.applied = None
        from _list_ui import observe_sends
        with observe_sends(self.c,sent):
            if apply:
                self.ui.mutate(lambda: self.frame.call('click', control))
            else:
                self.frame.call('click', control)
            if apply:
                self.applied = None
            self.ui.closed(self.frame, self.ui.source, (lambda: setattr(self, 'applied', True)) if apply else None)
            if apply:
                self.applied = True
            self.c._list_settings_editor = None
            self.ui.frame = self.frame = None


def run(S, c, key, handle, action, **options):
    out = dict(ok=False, target=key, complete=False)
    try:
        opts = L.validate_options(action, options)
    except Exception as exc:
        return dict(out, **error(c, exc))
    ed = Editor(S, c, key, handle, opts.get('max_rows', 500))
    ui = ed.ui
    writing = action in ('set_list_settings', 'reset_list_settings')
    with budget(S, c, opts.get('timeout', 180)):
        try:
            ed.open(action)
            if action == 'get_list_settings_fields':
                ui.stage = 'read_fields'
                out.update(ed.fields(opts.get('section', 'filters'), opts.get('max_depth'), opts.get('root_path')))
            elif action == 'get_list_settings':
                out.update(ed.read_sections(opts['sections'], opts.get('filter_hierarchy', False),
                                            opts.get('conditional_details', False), opts.get('rule_index')))
            elif writing:
                from _list_appearance import Appearance
                available = ed.sections()
                if action == 'reset_list_settings':
                    ui.stage = 'reset'
                    # Capture before and after in the editor; never infer the
                    # defaults from the absence of filters.
                    ed.read_sections(available, True, raw=True)
                    before_windows = ui.windows()
                    ui.mutate(lambda: ed.frame.call('click', ed.frame.one('ФормаСтандартныеНастройки', 'Button')))
                    active = S._window(c).get('key')
                    if active != ed.frame.window['key']:
                        roots = ui.windows()
                        if active in roots and active not in before_windows:
                            ui.child = Frame(ui, roots[active], None, [])
                        fail('list_settings_confirmation_required', 'Inspect the reset confirmation before continuing.')
                    sections = available
                else:
                    sections = [s for s in L.ALL_SECTIONS if opts.get(s) is not None]
                    if opts.get('conditional_updates') is not None:
                        sections.append('conditional_appearance')
                    ui.stage = 'preflight'
                    app = Appearance(ed)
                    for section in sections:
                        if section not in available:
                            fail('list_settings_section_unavailable', f'The {section} section is not available.')
                        if section != 'conditional_appearance':
                            ed.preflight_section(section, opts[section])
                    if 'conditional_appearance' in sections:
                        app.preflight(opts.get('conditional_appearance'), opts.get('conditional_updates'), opts.get('replace', False))
                    baseline = ed.read_sections(available, True, raw=True)
                    unchanged = {s: baseline[s] for s in available if s not in sections}
                    if 'filters' in unchanged:
                        unchanged['filter_layout'] = baseline['filter_layout']
                    accepted = {}
                    for section in sections:
                        if section == 'conditional_appearance':
                            accepted[section] = app.write(opts.get('conditional_appearance'), opts.get('conditional_updates'), opts.get('replace', False),
                                                          baseline[section])
                        else:
                            accepted[section] = ed.write_section(section, opts[section], opts.get('replace', False), baseline[section])
                    if ed.read_sections([s for s in available if s not in sections], True, raw=True) != unchanged:
                        fail('list_settings_changed', 'An unrequested settings section changed.')
                expected = ed.read_sections(sections, True, raw=True)
                if action == 'set_list_settings' and any(expected[s] != accepted[s] for s in sections):
                    fail('list_settings_changed', 'A settings section changed after its verified edits.')
                if action == 'set_list_settings' and 'conditional_appearance' in sections:
                    _, _, expected_details = Appearance(ed).witnesses()
                    if expected_details != ed.expected_rule_details:
                        fail('appearance_value_unconfirmed', 'The conditional appearance changed before applying settings.')
                else:
                    expected_details = None
                if ed.date_checks.get(None):
                    view,_=ed.section('filters')
                    ed.verify_saved_dates(view)
                ed.close(True)
                # Reopen only the same original list and confirm applied data.
                ui.stage = 'verify_applied'
                ed.open('get_list_settings')
                public = {}
                actual = ed.read_sections(sections, True, raw=True, public_out=public)
                ui.stage = 'verify_applied'
                if actual != expected:
                    fail('list_settings_value_unconfirmed', 'The applied list settings disagree with the accepted editor state.')
                if expected_details is not None:
                    _, _, actual_details = Appearance(ed).witnesses()
                    ui.stage = 'verify_applied'
                    if actual_details != expected_details:
                        fail('appearance_value_unconfirmed', 'The applied appearance rule details disagree with the accepted editor state.')
                if action == 'set_list_settings' and ed.read_sections([s for s in available if s not in sections], True, raw=True) != unchanged:
                    fail('list_settings_changed', 'An unrequested section changed after applying settings.')
                if ed.date_checks.get(None):
                    view,_=ed.section('filters')
                    ui.stage='verify_applied'
                    ed.verify_saved_dates(view)
                out.update(public, applied=True, completed=ed.completed)
                ed.close(False)
            failure_stage = ui.stage
            if not writing and ed.opened and ed.frame is not None and ui.child is None and safe(c):
                ed.close(False)
            out['ok'] = not bool(out.get('code'))
            if action not in ('get_list_settings_fields', 'get_list_settings') or not (
                    out.get('scope') == 'available_field_tree' or opts.get('conditional_details')):
                out['complete'] = True
            if out.get('truncated'):
                out['complete'] = False
            if ed.hierarchy_incomplete:
                out.update(complete=False, filter_hierarchy_complete=False)
            out['settings_open'] = ed.frame is not None
            if not out['ok']:
                ui.result_state(out)
                out['stage'] = failure_stage
            if ed.record_witness is not None:
                out['_record_witness'] = ed.record_witness
        except Exception as exc:
            failure_stage = ui.stage
            out.update(error(c, exc), ok=False, complete=False)
            if ed.tree_restored is not None and not writing:
                out['tree_restored'] = ed.tree_restored
            if not writing and ed.opened and ed.frame is not None and ui.child is None and safe(c):
                try:
                    ed.close(False)
                except Exception:
                    pass
            ui.result_state(out)
            out['stage'] = failure_stage
        if writing:
            out.update(applied=ed.applied, changes_started=ui.changes_started, completed=ed.completed)
        if ui.child is not None and ed.frame is not None:
            remembered = getattr(c, '_list_settings_editor', None)
            if remembered and same(remembered['form'], ed.frame.form):
                remembered['child'] = ui.child.window
        return out


def replay_detail(detail, schema_version):
    # v1 projected filters did not include Date, but raw_filters already
    # preserved it. Never discard raw dates or other witness fields.
    if schema_version == 1 and isinstance(detail.get('filters'), list):
        return dict(detail, filters=[{k:v for k,v in node.items() if k != 'date'} for node in detail['filters']])
    return detail


def replay_options(S, c, action, args, witness, *, schema_version=1):
    """Resolve recorded appearance patches against the current observable state.

    Rule positions affect formatting priority, so a reordered summary is not
    the same recording precondition. Never use an old ordinal as a locator.
    """
    import inspect
    target = dict(key=args.get('key'), handle=args.get('handle'))
    options = {k: v for k, v in args.items() if k not in target}
    # Reject unrecognized arguments and malformed requests before opening UI.
    inspect.signature(getattr(S, 'tc_'+action)).bind(**args)
    patches = options.get('conditional_updates')
    if not patches:
        L.validate_options(action, options)
        return args
    if (action != 'set_list_settings' or not isinstance(patches, list) or
            not isinstance(witness, dict) or set(witness) != {'summary', 'rules'} or
            not isinstance(witness['summary'], list) or not isinstance(witness['rules'], list) or
            len(witness['rules']) != len(patches)):
        fail('invalid_scenario', 'The recorded appearance patch witness is invalid.')
    validation = dict(options, conditional_updates=[dict(p, if_match='recorded') for p in patches])
    L.validate_options(action, validation)
    timeout = options.get('timeout', 180)
    ed = Editor(S, c, **target, limit=options.get('max_rows', 500))
    from _list_appearance import Appearance
    with budget(S, c, timeout):
        ed.open('get_list_settings')
        try:
            app = Appearance(ed)
            _, rows, detail = app.witnesses()
            if raw_sequence(rows) != witness['summary']:
                fail('recorded_settings_changed', 'The recorded conditional appearance order or summary changed.')
            resolved = []
            for patch, expected in zip(patches, witness['rules']):
                if not isinstance(expected, dict) or set(expected) != {'index', 'detail'} or expected['index'] != patch['index']:
                    fail('invalid_scenario', 'The recorded rule witness does not match its patch.')
                i = patch['index']
                if i not in detail or replay_detail(detail[i], schema_version) != expected['detail'] or not app.distinguishable(rows, detail, i):
                    fail('recorded_settings_changed', 'The recorded conditional rule is missing, changed or ambiguous.')
                resolved.append(dict(patch, if_match=app.revision(rows, i, detail[i])))
            args = dict(args, conditional_updates=resolved)
        finally:
            if ed.opened and ed.frame is not None and ed.ui.child is None and safe(c):
                ed.close(False)
    return args
