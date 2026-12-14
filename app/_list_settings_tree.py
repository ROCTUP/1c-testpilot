"""Strict ordered observation of standard settings tables and visible trees.

No row count from SelectAllRows is used as a navigation bound. Native range
extension and independently observed edges distinguish equal neighbouring rows.
"""
from collections import Counter
from dataclasses import dataclass, field

import _field_batches as B
import _selection_proof as P
import _list_filter_dates as Dates
from _list_ui import fail, check, safe
import tc1c


HARD_LIMIT = 10000


@dataclass(frozen=True)
class Row:
    raw: dict
    values: dict
    expanded: bool | None = None


def raw_sequence(rows):
    return [r.raw for r in rows]


def stamp(rows):
    return [(r.raw, r.expanded) for r in rows]


def counts(rows):
    return Counter(P.signature(r.raw) for r in rows)


def checkbox(value):
    """An observational flag may be unavailable, never assumed false."""
    try:
        return B.checkbox_state(value)
    except B.Failure:
        return None


class View:
    def __init__(self, frame, table, columns, *, tree=False, empty=False, limit=HARD_LIMIT, project_date=False):
        self.frame, self.table, self.columns = frame, table, columns
        self.ui = frame.ui
        self.S, self.c = self.ui.S, self.ui.c
        self.tree, self.empty, self.limit = tree, empty, limit
        self.project_date = project_date
        self.mode = None
        self._after_move = False
        self.prefix = []
        self.complete = False
        titles = [col.get('title') for col in columns.values()]
        if not titles or any(not x for x in titles) or len(set(titles)) != len(titles):
            fail('list_settings_unreadable', 'Settings columns are missing or ambiguous.')
        if any(self.S._table_owner(col['key']) != table['key'] for col in columns.values()):
            fail('list_settings_unreadable', 'A settings column belongs to another table.')

    def guard(self):
        self.frame.guard()
        if self.S._cell_flag(self.c, self.S.G.CURRENT_MODE_IS_EDIT, **P.address(self.table)) is not False:
            fail('row_edit_pending', 'Finish the settings row editor before navigation.')

    def prepare(self):
        self._after_move = False
        self.guard()
        self.ui.live(self.table)
        problem = self.S._table_page_error(self.c, self.table['key'], strict=True)
        if problem:
            B.require_result(problem)

    def move(self, action, **kw):
        self.guard()
        self._after_move = False
        # The table, column map and active page were verified by prepare().
        # Reusing that observation avoids generic discovery/readback of the
        # entire form for every step in a verified ordinal traversal.
        G, S, c = self.S.G, self.S, self.c
        toggle = kw.get('toggle_selection', False)
        direct = {'goto_first_row': G.GOTO_FIRST_ROW, 'goto_next_row': G.GOTO_NEXT_ROW,
                  'goto_previous_row': G.GOTO_PREVIOUS_ROW, 'goto_last_row': G.GOTO_LAST_ROW}
        if action in direct:
            guid, middle, kinds, pad = direct[action], b'\xe2' if toggle else S.RS, ('read',), None
        elif action == 'goto_row':
            guid, middle, kinds, pad = G.GOTO_ROW, tc1c.mk_gotorow(fields=[], toggle_selection=toggle), ('read',), None
        elif action in ('expand','collapse','go_one_level_up','go_one_level_down'):
            guid = {'expand':G.EXPAND_TABLE, 'collapse':G.COLLAPSE_TABLE,
                    'go_one_level_up':G.GO_ONE_LEVEL_UP,'go_one_level_down':G.GO_ONE_LEVEL_DOWN}[action]
            base = (b'\xe2\xcb\x55' if kw.get('subordinates') else b'\xe1\xcb\x55') if action == 'expand' else S.RC
            middle, kinds, pad = tc1c.mk_tree_middle(base), ('action','commit'), tc1c.tree_row_pad(None)
        else:
            return self.ui.call(action, self.table, **kw)
        if not S._guid_available(c, guid):
            fail('unsupported_platform_version', 'The native tree navigation method is unavailable.')
        S._code_execution.guard(c, guid, self.table['key'])
        for kind in kinds:
            check(c)
            B.require_result(c.send_cmd(guid, **P.address(self.table), kind=kind, middle=middle, pad=pad))
        self._after_move = True

    def selected(self):
        # A guarded navigation followed immediately by its exact-receiver
        # collection is one observation. Do not repeat both window and mode
        # RPCs between these two frames. Every next navigation/mutation and
        # the final result still verify the active clean editor.
        if self._after_move:
            check(self.c)
        else:
            self.guard()
        self._after_move = False
        return P.collection(self.S, self.c, self.table, exact_receiver=True)

    def cell(self, column):
        check(self.c)
        return P.current_cell(self.S, self.c, self.table, column['name'], raw_value=True, exact_receiver=True)

    def values(self, raw):
        if any(col['title'] not in raw for name, col in self.columns.items() if name != 'date'):
            fail('list_settings_unreadable', 'The native row does not cover the expected settings columns.')
        result = {k: raw[col['title']] for k, col in self.columns.items() if k != 'date'}
        if self.project_date:
            col = self.columns.get('date')
            result['date'] = raw.get(col['title']) if col else None
        return result

    def current(self, raw, *, expanded=True):
        values = self.values(raw)
        # A range delta is evidence of movement. Read cells independently to
        # bind that added entry to the actual current row, not a neighbour.
        for k, col in self.columns.items():
            if k == 'date':
                values[k] = Dates.read_date_cell(self.S, self.c, self.table, col, values[k])
                continue
            val = self.cell(col)
            if val != values[k] and not (val is None and values[k] == ''):
                fail('list_settings_changed', 'Current settings cells disagree with the selected row.', column=k)
        flag = None
        if expanded and self.tree:
            S, c = self.S, self.c
            r = c.send_cmd(S.G.EXPANDED, **P.address(self.table), kind='read',
                           middle=tc1c.mk_tree_middle(b'\xe1\xcb\x55'), pad=tc1c.tree_row_pad(None))
            flag = S._scalar(r, tc1c.decode_expanded)
            if type(flag) is not bool:
                fail('list_settings_unreadable', 'A tree expansion state is unknown.')
        return Row(dict(raw), values, flag)

    def empty_probe(self):
        if not self.empty:
            return False
        # Only these explicitly registered standard table roles use the empty
        # shortcut. Never ask GetSelectedRows of a proven-empty grouping/CF
        # table: that command hangs on tested 8.3 clients.
        anchors = [(k, self.columns[k]) for k in self.columns if k in ('enabled', 'field', 'appearance')]
        if len(anchors) < 2:
            return False
        observations = []
        for k, col in anchors[:2]:
            try:
                observations.append((k, self.cell(col)))
            except tc1c.OperationError as exc:
                if exc.status != 11:
                    raise
                observations.append(('empty', None))
        if all(k == 'empty' for k, v in observations):
            self.guard()
            if self.S._guid_available(self.c, self.S.G.GET_CURRENT_ROW):
                r = self.c.send_cmd(self.S.G.GET_CURRENT_ROW, **P.address(self.table), kind='read', middle=self.S.RC)
                if not r.get('ok') or not tc1c.empty_current_row(r['raw'], self.table['key']):
                    fail('list_settings_unreadable', 'The native current row does not confirm the empty settings table.')
            return True
        if any(k == 'empty' for k, v in observations):
            fail('list_settings_unreadable', 'The empty-table witnesses disagree.')
        # Successful null-valued cells do not establish a current row.
        # Orders alone have a researched synthetic, all-empty row.
        if (self.columns.keys() != {'field','direction','enabled'} and not any(
                checkbox(v) is not None if k == 'enabled' else isinstance(v, str) and bool(v)
                for k, v in observations)):
            fail('list_settings_unreadable', 'The settings cells do not prove a current row.')
        return False

    def first(self, *, allow_empty=False, root=True):
        self.move('goto_first_row')
        if allow_empty and self.empty_probe():
            return None
        chosen = self.selected()
        if not chosen:
            # In a single-selection table navigation at the current edge
            # need not select that row. Prove a live cell before selecting it.
            if not any(self.cell(col) is not None for col in self.columns.values()):
                fail('list_settings_unreadable', 'The first settings row could not be established.')
            self.move('goto_row')
            chosen = self.selected()
        if len(chosen) > 1:
            # There is a selected current row after navigation; only then
            # collapse the range, not on an unknown/empty table.
            self.move('goto_row')
            chosen = self.selected()
        if len(chosen) != 1:
            fail('list_settings_unreadable', 'Could not establish a single current row.')
        first = self.current(chosen[0])
        if self.tree and root:
            try:
                self.move('go_one_level_up')
                refused = False
            except tc1c.OperationError as exc:
                if exc.status != 12: raise
                refused = True
            if not refused or self.selected() != chosen:
                fail('list_settings_unreadable', 'The first tree row is not a confirmed root.')
        self.move('goto_previous_row', toggle_selection=True)
        left = self.selected()
        if not left:
            if self.current(chosen[0]) != first:
                fail('list_settings_unreadable', 'The first settings row changed.')
            self.move('goto_row')
            left = self.selected()
        if left != chosen or self.current(chosen[0]) != first:
            fail('list_settings_unreadable', 'The left edge of the settings table could not be established.')
        return first

    def clear_current(self, expected):
        if self.selected() != [expected.raw]:
            fail('list_settings_changed', 'The single selected settings row changed.')
        self.move('goto_row', toggle_selection=True)
        if self.selected():
            fail('selection_cleanup_failed', 'The current row selection could not be cleared.')

    def single_walk(self, first, direction):
        rows = [first]
        while True:
            self.clear_current(rows[-1])
            self.move(direction)
            selected = self.selected()
            if not selected:
                return rows
            if len(selected) != 1:
                fail('list_settings_changed', 'Selection mode changed during the settings scan.')
            if len(rows) >= self.limit:
                self.limit_failure()
            rows.append(self.current(selected[0]))

    def limit_failure(self):
        fail('list_settings_limit', f'The visible settings range exceeds {self.limit} rows.')

    def read(self):
        self.prepare()
        self.prefix, self.complete = [], False
        first = self.first(allow_empty=True)
        if first is None:
            self._after_move = False
            self.guard()
            self.complete = True
            return []
        self.prefix = [first]
        self.move('goto_next_row', toggle_selection=True)
        selected = self.selected()
        if len(selected) <= 1:
            # A singleton may be the entire range, or a single-selection
            # table with a duplicate neighbour. Diagnose via movement markers.
            start = self.first()
            if start != first:
                fail('list_settings_changed', 'The first settings row changed during the scan.')
            self.clear_current(start)
            self.move('goto_previous_row')
            previous = self.selected()
            if not previous:
                self.mode = 'single'
                self.move('goto_row')
                if self.selected() != [first.raw]:
                    fail('list_settings_unreadable', 'The first single-selection row changed.')
                self.prefix = self.single_walk(first, 'goto_next_row')
                self.move('goto_last_row')
                selected = self.selected()
                if not selected:
                    # The move may remain at the last row with its selection
                    # cleared. Verify its cells before the unqualified select.
                    if self.current(self.prefix[-1].raw) != self.prefix[-1]:
                        fail('list_settings_unreadable', 'The last current row changed.')
                    self.move('goto_row')
                    selected = self.selected()
                if selected != [self.prefix[-1].raw]:
                    fail('list_settings_unreadable', 'The right edge disagrees with the single-selection scan.')
                last = self.current(selected[0])
                if list(reversed(self.single_walk(last, 'goto_previous_row'))) != self.prefix:
                    fail('list_settings_changed', 'The backward settings scan disagrees with the forward scan.')
                self.move('goto_row')
                return self.finish_rows()
            if previous != [first.raw]:
                fail('list_settings_unreadable', 'The settings selection mode is unknown.')
            self.mode = 'multiple'
            if self.first() != first:
                fail('list_settings_changed', 'The first settings row changed.')
            self.move('goto_next_row', toggle_selection=True)
            selected = self.selected()
        self.mode = 'multiple'
        while True:
            prior = counts(self.prefix)
            now = P.multiset(selected)
            if now == prior:
                if self.current(self.prefix[-1].raw) != self.prefix[-1]:
                    fail('list_settings_changed', 'The current row changed without range extension.')
                break
            delta = now - prior
            if prior - now or sum(delta.values()) != 1 or len(selected) != len(self.prefix) + 1:
                fail('list_settings_unreadable', 'The selected range did not extend by exactly one settings row.')
            if len(self.prefix) >= self.limit:
                self.limit_failure()
            raw = dict(next(iter(delta)))
            self.prefix.append(self.current(raw))
            self.move('goto_next_row', toggle_selection=True)
            selected = self.selected()
        # Independently verify the end and complete selected range, not just
        # the last successful movement or equality of displayed values.
        if self.first() != first:
            fail('list_settings_changed', 'The settings range start changed.')
        self.move('goto_last_row', toggle_selection=True)
        if P.multiset(self.selected()) != counts(self.prefix) or self.current(self.prefix[-1].raw) != self.prefix[-1]:
            fail('list_settings_unreadable', 'The independent end range disagrees with the settings scan.')
        self.move('goto_next_row', toggle_selection=True)
        if P.multiset(self.selected()) != counts(self.prefix):
            fail('list_settings_unreadable', 'The confirmed last settings row has a successor.')
        self.move('goto_row')
        if self.selected() != [self.prefix[-1].raw]:
            fail('list_settings_changed', 'The last settings row could not be isolated.')
        return self.finish_rows()

    def finish_rows(self):
        self._after_move = False
        self.guard()
        # The synthetic empty order row is proof of emptiness only after the
        # complete range has been independently established.
        if self.empty and self.columns.keys() == {'field','direction','enabled'}:
            blank = [r for r in self.prefix if not any(r.raw.values())]
            if blank:
                if len(self.prefix) != 1:
                    fail('list_settings_unreadable', 'A synthetic empty order row coexists with real rows.')
                self.complete = True
                return []
        self.complete = True
        return list(self.prefix)

    def position(self, rows, index, *, reverse=True):
        if not 0 <= index < len(rows):
            fail('list_settings_changed', 'The requested settings position is no longer available.')
        self.prepare()
        if self.first() != rows[0]:
            fail('list_settings_changed', 'The settings start changed before positioning.')
        for i in range(1, index + 1):
            if self.mode == 'single':
                self.clear_current(rows[i-1])
                self.move('goto_next_row')
                if self.selected() != [rows[i].raw]:
                    fail('list_settings_changed', 'Single-row positioning disagrees with the scan.')
            else:
                self.move('goto_next_row', toggle_selection=True)
        if self.mode != 'single' and P.multiset(self.selected()) != counts(rows[:index+1]):
            fail('list_settings_changed', 'The settings range changed before positioning.')
        if self.mode != 'single':
            self.move('goto_row')
        if self.selected() != [rows[index].raw] or self.current(rows[index].raw) != rows[index]:
            fail('list_settings_changed', 'The addressed settings row is not current.')
        if reverse and sum(r.raw == rows[index].raw for r in rows) > 1:
            if self.mode == 'single':
                for i in range(index, 0, -1):
                    self.clear_current(rows[i])
                    self.move('goto_previous_row')
                    if self.selected() != [rows[i-1].raw]:
                        fail('list_settings_changed', 'The reverse ordinal could not be confirmed.')
                self.clear_current(rows[0])
                self.move('goto_previous_row')
                if self.selected():
                    fail('list_settings_changed', 'The reverse scan did not reach the first row.')
            else:
                self.move('goto_first_row', toggle_selection=True)
                if P.multiset(self.selected()) != counts(rows[:index+1]):
                    fail('list_settings_changed', 'The reverse range did not confirm the ordinal.')
            self.position(rows, index, reverse=False)
        self.guard()
        return rows[index]


@dataclass
class Node:
    row: Row
    children: list = field(default_factory=list)


class Tree:
    """Normalize an existing visible view, then expand only requested branches."""
    def __init__(self, view):
        self.view = view
        self.original = view.read()
        self.visible = list(self.original)
        self.roots = [Node(r) for r in self.original]
        self.visited = set()
        self.restored = False
        self.valid = True
        self.original_collapses = []

    def verify_change(self, before, after, index, removed):
        # Ignore the expansion flag of the actual parent, not any other row.
        if (stamp(before[:index]) != stamp(after[:index]) or before[index].raw != after[index].raw
                or stamp(before[index+1+removed:]) != stamp(after[index+1:])):
            fail('list_settings_changed', 'A tree operation changed rows outside the expected branch.')

    def collapse_at(self, index):
        before = self.visible
        self.view.position(before, index)
        self.valid = False
        self.view.move('collapse')
        after = self.view.read()
        removed = len(before) - len(after)
        if removed < 0 or index >= len(after) or after[index].expanded is not False:
            fail('list_settings_changed', 'The requested settings branch did not collapse.')
        self.verify_change(before, after, index, removed)
        self.visible = after
        self.valid = True
        return removed

    def normalize(self):
        # Bottom-up: descendants already collapsed, hence removed entries are
        # the direct children, even when their captions are identical.
        tokens = self.roots
        for index in range(len(self.visible)-1, -1, -1):
            if index >= len(self.visible) or not self.visible[index].expanded:
                continue
            before = list(self.visible)
            removed = self.collapse_at(index)
            self.original_collapses.append((index, before[index], before[index+1:index+1+removed]))
            tokens[index].children = tokens[index+1:index+1+removed]
            del tokens[index+1:index+1+removed]
        return self

    def expand_at(self, index):
        before = self.visible
        if before[index].expanded:
            fail('list_settings_changed', 'The target branch was already expanded unexpectedly.')
        self.view.position(before, index)
        self.valid = False
        self.view.move('expand', subordinates=False)
        after = self.view.read()
        added = len(after) - len(before)
        if added < 0 or index >= len(after):
            fail('list_settings_changed', 'The requested settings branch changed unexpectedly.')
        self.verify_change(after, before, index, added)
        if added and (after[index].expanded is not True or any(r.expanded for r in after[index+1:index+1+added])):
            fail('list_settings_changed', 'Expanded descendants are not a confirmed direct child range.')
        if not added and after[index].expanded:
            fail('list_settings_unreadable', 'The expansion state contradicts the visible child range.')
        self.visible = after
        if added:
            # Independently bind the first direct child to the current parent.
            self.view.position(after, index)
            self.view.move('go_one_level_down')
            selected = self.view.selected()
            if selected != [after[index+1].raw]:
                fail('list_settings_changed', 'The expanded branch did not yield its first child.')
            self.view.move('go_one_level_up')
            if self.view.selected() != [after[index].raw]:
                fail('list_settings_changed', 'The expanded branch parent could not be confirmed.')
            if sum(r.raw == after[index].raw for r in after) > 1:
                if self.view.mode == 'single':
                    reverse = self.view.single_walk(after[index], 'goto_previous_row')
                    valid = list(reversed(reverse)) == after[:index+1]
                else:
                    self.view.move('goto_first_row', toggle_selection=True)
                    valid = P.multiset(self.view.selected()) == counts(after[:index+1])
                if not valid:
                    fail('list_settings_changed', 'The returned parent ordinal could not be confirmed.')
        self.valid = True
        return added

    def restore(self, *, verify=True):
        # Undo only the collapses actually performed, in reverse order. This
        # also works after a bounded normalization failed partway through.
        if not self.valid or verify and stamp(self.view.read()) != stamp(self.visible):
            fail('tree_restore_failed', 'The visible tree changed before restoring its expansion.')
        while self.original_collapses:
            pos, parent, children = self.original_collapses[-1]
            if pos >= len(self.visible) or self.visible[pos].raw != parent.raw:
                fail('tree_restore_failed', 'An original tree occurrence changed.')
            n = self.expand_at(pos)
            if n != len(children) or stamp(self.visible[pos+1:pos+1+n]) != stamp(children):
                fail('tree_restore_failed', 'The original child range changed.')
            self.original_collapses.pop()
        if stamp(self.visible) != stamp(self.original):
            fail('tree_restore_failed', 'The original visible tree was not restored.')
        self.restored = True

    def charge(self, locator):
        self.visited.add(locator)
        if len(self.visited) > HARD_LIMIT:
            fail('list_settings_limit', 'The available-field traversal exceeds 10000 visited nodes.')

    def matches(self, path):
        """Return all matching paths, including duplicate intermediate captions."""
        found = []
        string = isinstance(path, str)

        # Iterative traversal: an explicit full path can exceed Python's
        # recursion depth; only the visit limit/deadline limits that path.
        stack = [dict(start=0, count=len(self.visible), offset=0, components=(), locator=(), rest=path, opened=None)]
        try:
            while stack:
                branch = stack[-1]
                i = branch['offset']
                if i >= branch['count']:
                    stack.pop()
                    if branch['opened'] is not None:
                        self.collapse_at(branch['opened'])
                    continue
                branch['offset'] += 1
                pos = branch['start']+i
                label = self.visible[pos].values['field']
                if not isinstance(label, str) or not label:
                    fail('list_settings_unreadable', 'An available field caption is unavailable.')
                loc = (*branch['locator'], i)
                components = (*branch['components'], label)
                rest = branch['rest']
                self.charge(loc)
                if string:
                    exact = rest == label
                    child = rest[len(label)+1:] if rest.startswith(label+'.') else None
                else:
                    exact = len(rest) == 1 and rest[0] == label
                    child = rest[1:] if len(rest) > 1 and rest[0] == label else None
                if exact:
                    found.append((loc, components))
                if child:
                    n = self.expand_at(pos)
                    if n:
                        stack.append(dict(start=pos+1, count=n, offset=0, components=components,
                                          locator=loc, rest=child, opened=pos))
        finally:
            if self.valid and safe(self.view.c):
                for branch in reversed(stack):
                    if branch['opened'] is not None:
                        self.collapse_at(branch['opened'])
        return found

    def resolve(self, path):
        found = self.matches(path)
        if len(found) != 1:
            fail('ambiguous_settings_field' if found else 'list_settings_field_unavailable',
                 'The requested full field path is missing or ambiguous.', field_path=path, matches=len(found))
        return found[0]

    def select(self, locator, components):
        start, count = 0, len(self.visible)
        opened = []
        try:
            for depth, (index, label) in enumerate(zip(locator, components)):
                pos = start+index
                if index >= count or self.visible[pos].values['field'] != label:
                    fail('list_settings_changed', 'The selected available field path changed.')
                if depth+1 == len(locator):
                    self.view.position(self.visible, pos)
                    return pos, opened
                n = self.expand_at(pos)
                if not n:
                    fail('list_settings_field_unavailable', 'An intermediate field branch is no longer available.')
                opened.append(pos)
                start, count = pos+1, n
            fail('list_settings_field_unavailable', 'A field path must not be empty.')
        except Exception:
            if self.valid and safe(self.view.c):
                for pos in reversed(opened):
                    self.collapse_at(pos)
            raise

    def catalogue(self, depth, limit, root_path=None):
        emitted = []
        truncated, depth_limited = False, False
        start, length, base, root_loc, opened = 0, len(self.visible), (), (), []
        def visit(start, count, path, loc, parent, level, later=False):
            nonlocal truncated, depth_limited
            for i in range(count):
                if len(emitted) >= limit:
                    truncated = True
                    return
                pos = start+i
                label = self.visible[pos].values['field']
                address = (*loc, i)
                self.charge(address)
                components = (*path, label)
                node = dict(id=len(emitted), parent_id=parent, depth=level, field=label,
                            path='.'.join(components), children='unscanned')
                emitted.append(node)
                if level == depth:
                    depth_limited = True
                    continue
                if len(emitted) >= limit and (later or i+1 < count):
                    truncated = True
                    return
                n = self.expand_at(pos)
                if not n:
                    node['children'] = 'leaf'
                    continue
                try:
                    visit(pos+1, n, components, address, node['id'], level+1, later or i+1 < count)
                    node['children'] = 'partial' if truncated else 'read'
                finally:
                    if self.valid and safe(self.view.c):
                        self.collapse_at(pos)
                if truncated:
                    return
        try:
            if root_path is not None:
                root_loc, base = self.resolve(root_path)
                pos, opened = self.select(root_loc, base)
                length = self.expand_at(pos)
                start = pos+1
                if length:
                    opened.append(pos)
            visit(start, length, base, root_loc, None, 1)
        finally:
            if self.valid and safe(self.view.c):
                for pos in reversed(opened):
                    self.collapse_at(pos)
        duplicate = Counter(n['path'] for n in emitted)
        result = dict(fields=emitted, scope='available_field_tree', complete=not truncated,
                      truncated=truncated, depth_limited=depth_limited,
                      ambiguous_paths=[k for k, n in duplicate.items() if n > 1])
        return result


def parent_ordinal(view, rows, index):
    """Observe a direct native parent and distinguish equal parent rows."""
    view.position(rows, index)
    view.move('go_one_level_up')
    selected = view.selected()
    if len(selected) != 1:
        fail('list_settings_unreadable', 'The native filter parent could not be isolated.')
    actual = view.current(selected[0])
    candidates = [j for j, row in enumerate(rows) if row == actual]
    if len(candidates) == 1:
        return candidates[0]
    if view.mode == 'multiple':
        view.move('goto_first_row', toggle_selection=True)
        prefix = view.selected()
        parent = len(prefix)-1
        if parent not in candidates or P.multiset(prefix) != counts(rows[:parent+1]):
            fail('list_settings_unreadable', 'The filter parent ordinal could not be established.')
        return parent
    reverse = view.single_walk(actual, 'goto_previous_row')
    parent = len(reverse)-1
    if parent not in candidates or list(reversed(reverse)) != rows[:parent+1]:
        fail('list_settings_unreadable', 'The single-selection filter parent is ambiguous.')
    return parent


def hierarchy(view, *, limit=HARD_LIMIT, keep_expanded=False):
    """Read a finite filter hierarchy via native parent transitions.

    Unlike metadata field traversal, there is no reason to collapse and
    re-expand all already open groups on every write. Prove their parent
    ordinals directly; only expand previously closed groups, and restore those
    expansions in reverse order when reading.
    """
    tree = Tree(view)
    if not tree.visible or tree.visible[0].values.get('caption') not in ('Отбор', 'Filter items') or any(
            tree.visible[0].values.get(k) for k in ('field','group_type','comparison','value','enabled')):
        fail('list_settings_unreadable', 'The standard filter root could not be identified.')
    opened, pos = [], 0
    view.tree_restored = False
    try:
        while pos < len(tree.visible):
            if len(tree.visible) > limit:
                fail('list_settings_limit', 'The filter hierarchy exceeds the reading limit.')
            row = tree.visible[pos]
            if (pos == 0 or row.values.get('group_type')) and not row.expanded:
                if tree.expand_at(pos):
                    opened.append(pos)
            pos += 1
        rows = list(tree.visible)
        known_groups = {'Группа И', 'Группа Или', 'Группа Не', 'AND group', 'OR group', 'NOT group'}
        view.hierarchy_complete = all(
            (r.values.get('group_type') in known_groups and not r.values.get('field') and
             not r.values.get('comparison') and not r.values.get('value') or
             not r.values.get('group_type') and bool(r.values.get('field'))) and
            checkbox(r.values.get('enabled')) is not None for r in rows[1:])
        if keep_expanded and not view.hierarchy_complete:
            fail('list_settings_unreadable', 'An unknown logical filter node prevents a verified write.')
        nodes = []
        ancestors = []
        for i, row in enumerate(rows):
            if i == 0:
                parent, depth = None, 0
            else:
                parent = parent_ordinal(view, rows, i)
                if parent >= i or parent not in ancestors or parent and not rows[parent].values.get('group_type'):
                    fail('list_settings_unreadable', 'The native filter parent is outside the current branch.')
                ancestors = ancestors[:ancestors.index(parent)+1]
                depth = nodes[parent]['depth']+1
            nodes.append(dict(row.values, id=i, parent_id=parent, depth=depth))
            ancestors.append(i)
    finally:
        if not keep_expanded and tree.valid and safe(view.c):
            # Before undoing an expansion, establish that the same visible
            # sequence still exists. Never restore against a stale ordinal.
            if stamp(view.read()) != stamp(tree.visible):
                fail('tree_restore_failed', 'The filter tree changed before restoration.')
            for index in reversed(opened):
                tree.collapse_at(index)
            if stamp(tree.visible) != stamp(tree.original):
                fail('tree_restore_failed', 'The original filter expansion was not restored.')
            view.tree_restored = True
    if not keep_expanded and not view.tree_restored:
        fail('tree_restore_failed', 'The original filter expansion could not be restored.')
    return nodes, rows
