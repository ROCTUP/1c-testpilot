"""Ownership and bounded native dialogs shared by dynamic-list workflows."""
from contextlib import contextmanager, nullcontext
import time

import _field_batches as B
import _selection_proof as P
import tc1c


def fail(code, message, **details):
    raise B.Failure(code, message, details=details)


def same(a, b):
    return bool(a and b and a.get('key') == b.get('key') and a.get('handle') and
                a.get('handle') == b.get('handle'))


def unchanged_windows(before,after,*,opened=(),closed=()):
    return (set(after)-set(before)==set(opened) and set(before)-set(after)==set(closed)
            and all(same(before[k],after[k]) for k in before.keys() & after.keys()))


def check(c):
    deadline = getattr(c, '_io_deadline', None)
    if deadline is not None and time.monotonic() >= deadline:
        raise TimeoutError('The list operation deadline expired.')
    if getattr(c, '_pending', 0) or getattr(c, '_interrupted', False):
        fail('list_settings_state_unknown', 'The client has an unresolved reply. Inspect or reconnect before continuing.')


def safe(c):
    try:
        check(c)
        scope = tc1c.UI_COMPOSITION.get()
        if getattr(c, '_ui_action_unsettled', None) or getattr(c, '_pending_uncertain', False) or (
                scope is not None and (scope.pair is not None or scope.unknown)):
            return False
        # Real TestClient has s; lightweight protocol fixtures need not.
        return not ('s' in vars(c) and c.s is None)
    except Exception:
        return False


@contextmanager
def observe_sends(c,observer):
    scope=tc1c.UI_COMPOSITION.get()
    if scope is not None and scope.c is c:
        # Only record an attempted effect after Scope.command_sending has
        # passed its final deadline/transport check. The generic observer
        # fires before that check.
        with scope.observe_sends(observer):
            yield
        return
    token=tc1c.COMMAND_OBSERVERS.set((*tc1c.COMMAND_OBSERVERS.get(),observer))
    try:
        yield
    finally:
        tc1c.COMMAND_OBSERVERS.reset(token)


@contextmanager
def budget(S, c, timeout):
    old = getattr(c, '_io_deadline', None)
    limit = time.monotonic() + timeout
    c._io_deadline = min(limit, old) if old is not None else limit
    token = B.STRICT_PENDING.set(True)
    transport = tc1c.STRICT_COMPOSITION.set(True)
    try:
        with S._refs.observation(c) if S._refs.observed(c) is None else nullcontext():
            check(c)
            yield
    finally:
        tc1c.STRICT_COMPOSITION.reset(transport)
        B.STRICT_PENDING.reset(token)
        c._io_deadline = old


def error(c, exc, code='list_settings_timeout'):
    if isinstance(exc, (TimeoutError, tc1c.CommandNotSentTimeout)):
        return dict(code=code, error='The list operation timed out. Inspect its current state before retrying.')
    return B.error(exc)


class Frame:
    def __init__(self, ui, window, form, objects):
        self.ui, self.window, self.form = ui, window, form
        self.objects = objects

    def guard(self):
        self.ui.active(self.window['key'])

    def refresh(self):
        if self.ui.strict_choice:
            from _choice_scan import form_nodes
            scope=tc1c.UI_COMPOSITION.get()
            if scope is None:fail('window_state_unavailable','The choice observation is not owned.')
            nodes=form_nodes(scope,self.window,self.form)
            self.objects=[o for k,o in nodes.items() if k.startswith(self.form['key']+'.')]
            return self
        self.guard()
        S, c = self.ui.S, self.ui.c
        forms = B.strict_children(S, c, self.window['key'])
        if not any(same(o, self.form) for o in forms):
            fail('list_settings_changed', 'The owning standard form instance changed.')
        self.objects = self.ui.objects(self.form['key'])
        return self

    def one(self, name, cls=None, required=True):
        matches = [o for o in self.objects if o.get('name') == name and (cls is None or o.get('class') == cls)]
        if len(matches) == 1 and matches[0].get('handle'):
            return matches[0]
        if not matches and not required:
            return None
        fail('list_settings_unavailable', f'The standard control is missing or ambiguous: {name}.')

    def call(self, action, obj, **kw):
        self.guard()
        if self.ui.strict_choice and action=='get_text' and not kw and obj.get('type')=='InputField':
            # Find reads the same known scalar controls repeatedly. Use the
            # exact native receiver/value decoder instead of rediscovering the
            # complete hierarchy through the public field action every time.
            import _check_observation as O
            scope=tc1c.UI_COMPOSITION.get()
            raw=scope.observation().native(self.ui.S.G.GET_DISPLAYED_TEXT,obj)
            return dict(ok=True,text=O.scalar(raw,self.ui.S.G.GET_DISPLAYED_TEXT,obj['key'],obj['type']))
        return self.ui.call(action, obj, **kw)

    def activate(self, obj):
        self.call('activate', obj)
        self.guard()

    def close(self, button, parent):
        self.refresh()
        self.call('click', self.one(button, 'Button'))
        self.ui.closed(self, parent)


class UI:
    def __init__(self, S, c, key, handle):
        self.S, self.c = S, c
        self.target = dict(key=key, handle=handle)
        self.source = None
        self.frame = None
        self.child = None
        self.stage = 'check_target'
        self.changes_started = False
        self.strict_choice=False

    def active(self, expected=None):
        check(self.c)
        return self.S._cell_window(self.c, expected)

    def windows(self):
        check(self.c)
        return P.open_windows(self.S, self.c)

    def objects(self, root):
        check(self.c)
        return self.S._search_objects(self.c, root, strict=True)

    def call(self, action, obj, **kw):
        check(self.c)
        return P.call(self.S, action, obj, **kw)

    def mutate(self, operation):
        """Mark actual sent edits, not preparation or a command-not-sent timeout."""
        G, c = self.S.G, self.c
        edit_guids = {getattr(G, item, None) for item in (
            'CLICK', 'INPUT_TEXT', 'CLEAR', 'SET_CHECK', 'CHOOSE_FROM_DROP_LIST',
            'SELECT_OPTION', 'DELETE_ROW', 'DELETE_ROWS', 'END_EDIT_ROW')}
        def sent(client, guid, key, kind):
            if client is c and guid in edit_guids:
                self.changes_started = True
        with observe_sends(c,sent):
            check(c)
            return operation()

    def live(self, obj):
        check(self.c)
        return B.live(self.S, self.c, obj)

    def source_frame(self, activate=True, read_only=False):
        S, c = self.S, self.c
        table = self.live(self.target)
        if table.get('class') != 'Table':
            fail('invalid_table', 'Address a dynamic list table.')
        owner = B.owner(S, table['key'])
        window = self.active()
        if not owner or S._collection_parent(owner) != window:
            fail('inactive_window', 'Activate the form containing the list first.')
        if not self.strict_choice:B.ensure_pending(S, c, None)
        B.ensure_area_pending(S, c, owner)
        if read_only:
            if S._cell_flag(c, S.G.CURRENT_VISIBLE, **P.address(table)) is not True:
                fail('target_hidden', 'The source table is not visibly available.')
        else:
            S._cell_ready(c, table['key'], table['handle'])
        err = S._table_page_error(c, table['key'], strict=True)
        if err:
            B.require_result(err)
        if S._cell_flag(c, S.G.CURRENT_MODE_IS_EDIT, **P.address(table)) is not False:
            fail('row_edit_pending', 'Finish or cancel editing the list row first.')
        roots = self.windows()
        if window not in roots:
            fail('window_state_unavailable', 'The list window is not in the open window collection.')
        forms = B.strict_children(S, c, window)
        form = next((o for o in forms if o['key'] == owner), None)
        if not form or not form.get('handle'):
            fail('form_unavailable', 'The owning form could not be identified.')
        if self.strict_choice:P.ensure_selection_pending(S,c,form)
        P.ensure_clean_form(S, c, form, spreadsheet=read_only)
        self.source = Frame(self, roots[window], form, self.objects(owner))
        self.target = table
        if activate:
            S._table_activate(c, table['key'], table['handle'], window)
            self.source.guard()
        return self.source

    def source_guard(self):
        if self.source is None:
            fail('form_unavailable', 'The list source is unknown.')
        self.source.guard()
        self.live(self.target)
        err = self.S._table_page_error(self.c, self.target['key'], strict=True)
        if err:
            B.require_result(err)

    def commands(self, kind):
        """Exact table-bound standard commands; a generic form button needs a unique table."""
        stem = self.target.get('name') or ''
        names, generic = {
            'find': (('Найти', 'Find', 'КонтекстноеМенюНайти', 'ContextMenuFind'), ('ФормаНайти', 'FormFind')),
            'clear': (('ОтменитьПоиск', 'CancelSearch', 'КонтекстноеМенюОтменитьПоиск', 'ContextMenuCancelSearch'),
                      ('ФормаОтменитьПоиск', 'FormCancelSearch')),
            'refresh': (('Обновить', 'Refresh', 'КонтекстноеМенюОбновить', 'ContextMenuRefresh'),
                        ('ФормаОбновить', 'FormRefresh')),
            'settings': (('НастроитьСписок', 'НастройкаСписка', 'ListSettings'), ('ФормаНастройкаСписка', 'FormListSettings')),
            'output': (('ВывестиСписок', 'OutputList', 'КонтекстноеМенюВывестиСписок', 'ContextMenuOutputList'),
                       ('ФормаВывестиСписок', 'FormOutputList', 'ВывестиСписок', 'OutputList')),
        }[kind]
        source = self.source.refresh()
        tables = [o for o in source.objects if o.get('class') == 'Table' and
                  B.owner(self.S, o['key']) == source.form['key']]
        sole = len(tables) == 1 and same(tables[0], self.target)
        def owning_table(obj):
            key = self.S._collection_parent(obj['key'])
            while key and self.S._key_class(key) not in ('Table', 'ManagedForm'):
                key = self.S._collection_parent(key)
            return key if self.S._key_class(key) == 'Table' else None
        prefixed = [stem + s for s in names] if stem else []
        if kind == 'refresh':
            choices = {}
            external_names = (*prefixed, *generic) if sole else ()
            for obj in source.objects:
                if (obj.get('class') != 'Button' or obj.get('type') != 'CommandBarButton'
                        or obj.get('title') not in ('Обновить', 'Refresh') or not obj.get('handle')
                        or B.owner(self.S, obj['key']) != source.form['key']):
                    continue
                owner = owning_table(obj)
                if ((owner == self.target['key'] and obj.get('name') in prefixed)
                        or (owner is None and obj.get('name') in external_names)):
                    choices[(obj['key'], obj['handle'])] = obj
            return list(choices.values())
        choices, external = [], []
        for name in prefixed:
            item = source.one(name, 'Button', required=False)
            if not item or B.owner(self.S, item['key']) != source.form['key']:
                continue
            owner = owning_table(item)
            if owner == self.target['key']:
                choices.append(item)
            elif owner is None and sole:
                external.append(item)
        choices.extend(external)
        if sole:
            for name in generic:
                item = source.one(name, 'Button', required=False)
                if item and B.owner(self.S, item['key']) == source.form['key'] and owning_table(item) is None:
                    choices.append(item)
        if not choices:
            codes = {'output': 'list_output_command_unavailable', 'settings': 'list_settings_unavailable'}
            fail(codes.get(kind, 'search_field_unavailable'),
                 'No unambiguous standard command belongs to the addressed table.')
        return choices

    def command(self, kind):
        choices = self.commands(kind)
        if kind == 'refresh':
            # Prefer an address inside the table. On a single-table form the
            # external command is usable only if the choice is unique.
            for table_bound in (True, False):
                enabled = []
                for obj in choices:
                    if (self.S._table_owner(obj['key']) == self.target['key']) != table_bound:
                        continue
                    self.source_guard()
                    state = self.S._cell_flag(self.c, self.S.G.CURRENT_ENABLE, **P.address(obj))
                    if type(state) is not bool:
                        fail('list_refresh_unavailable', 'The refresh command state is unavailable.')
                    if state:
                        enabled.append(obj)
                if len(enabled) > 1:
                    fail('list_refresh_unavailable', 'Several enabled refresh commands match the list.')
                if enabled:
                    return enabled[0]
            fail('list_refresh_unavailable', 'No enabled refresh command belongs to the addressed list.')
        # No fallback after sending a click. A disabled/unavailable candidate
        # can only be bypassed before mutation, on the same source form.
        for obj in choices:
            self.source_guard()
            enabled = self.S._cell_flag(self.c, self.S.G.CURRENT_ENABLE, **P.address(obj))
            if enabled is True:
                return obj
        codes = {'output': 'list_output_command_unavailable', 'settings': 'list_settings_unavailable'}
        fail(codes.get(kind, 'search_command_unavailable'),
             'The standard list command is not enabled.')

    def open_dialog(self, parent, operation, names, required=(), *, native=False, wait=3.):
        parent.refresh()
        before = self.windows()
        operation()
        # The click/start-choosing is native, but a form can be built after its
        # acknowledgement. Never answer or close an unrelated window.
        until = min(self.c._io_deadline, time.monotonic() + wait)
        while True:
            check(self.c)
            roots = self.windows()
            active = self.S._window(self.c)
            key = active.get('key') if active.get('ok') else None
            added = set(roots) - set(before)
            if key and key != parent.window['key']:
                if key not in added or len(added) != 1:
                    fail('window_changed', 'An unrelated window became active. Inspect it before continuing.')
                if self.strict_choice and not unchanged_windows(before,roots,opened=(key,)):
                    fail('window_changed','Opening Find changed unrelated windows.')
                if not same(roots.get(parent.window['key']), parent.window) or not any(
                        same(o, parent.form) for o in B.strict_children(self.S, self.c, parent.window['key'])):
                    fail('window_changed', 'The source editor disappeared while opening the new dialog.')
                forms = B.strict_children(self.S, self.c, key)
                cls = 'UnmanagedForm' if native else 'ManagedForm'
                forms = [o for o in forms if o.get('class') == cls]
                if len(forms) != 1 or not forms[0].get('handle') or (not native and forms[0].get('form_name') not in names):
                    fail('list_settings_unavailable', 'An unexpected editor opened. Inspect the active window.')
                frame = Frame(self, roots[key], forms[0], self.objects(forms[0]['key']))
                if self.strict_choice:frame.before=before
                for name, typ in required:
                    frame.one(name, typ)
                scope = tc1c.UI_COMPOSITION.get()
                if scope is not None:
                    # A native standard editor can reuse its window and form
                    # IDs when opened again. Bind only this newly proven
                    # child, not a stale address supplied by the caller.
                    current = scope.roots()
                    if not same(current.get(key),frame.window):
                        fail('window_changed','The owned dialog was replaced.')
                    actual = scope.forms_of(frame.window)
                    if len(actual)!=1 or not same(actual[0],frame.form):
                        fail('window_changed','The owned dialog form was replaced.')
                    objects = scope.structure(frame.form['key'])
                    frame.objects = objects
                    for obj in (frame.window,frame.form,*objects):
                        if obj.get('handle'):
                            scope.step_proofs[(obj['key'],obj['handle'])]=scope.revision(obj['key'])
                    for name, typ in required:
                        frame.one(name, typ)
                self.child = frame
                return frame
            if added and (len(added) > 1 or key and key != parent.window['key']):
                fail('window_changed', 'Another window opened during the list operation.')
            if time.monotonic() >= until:
                fail('list_settings_unavailable', 'The expected standard editor did not open.')
            time.sleep(min(.05, max(0., until - time.monotonic())))

    def closed(self, frame, parent, on_closed=None):
        check(self.c)
        roots = self.windows()
        scope = tc1c.UI_COMPOSITION.get()
        if scope is not None:
            scope.observe_structure(roots.values(),recursive=False)
        if frame.window['key'] in roots:
            # The expected separate dialog must actually disappear.
            fail('list_settings_still_open', 'The standard editor is still open. Inspect its messages.')
        if self.strict_choice and not unchanged_windows(frame.before,roots):
            fail('window_changed','Closing Find changed unrelated windows.')
        if parent.window['key'] not in roots or not same(roots[parent.window['key']], parent.window):
            fail('window_changed', 'The source window instance changed.')
        self.active(parent.window['key'])
        forms = B.strict_children(self.S, self.c, parent.window['key'])
        if not any(same(o, parent.form) for o in forms):
            fail('window_changed', 'The source form instance changed.')
        if parent is self.source:
            # The positive acceptance witness belongs to the original list,
            # not another form/table which now occupies the same window.
            self.live(self.target)
        if on_closed is not None:
            on_closed()
        parent.refresh()
        self.child = None if parent is self.frame or parent is self.source else parent
        B.ensure_pending(self.S, self.c, None)

    def choose(self, frame, field, value, *, drop=True):
        frame.guard()
        self.live(field)
        if drop:
            frame.call('open_drop_list', field)
        choices = P.collection(self.S, self.c, field, choices=True, exact_receiver=True)
        matches = [i for i, item in enumerate(choices) if item['text'] == value]
        if len(matches) != 1:
            if drop:
                frame.call('close_drop_list', field)
            fail('list_settings_choice_unavailable', 'Specify one exact displayed option.',
                 available_choices=[r['text'] for r in choices])
        if P.collection(self.S, self.c, field, choices=True, exact_receiver=True) != choices:
            fail('list_settings_changed', 'The list of choices changed before selection.')
        frame.call('choose_from_drop_list' if drop else 'select_option', field, value=matches[0] if drop else value)

    def result_state(self, out):
        """Observe live diagnostics only while there is a safe budget."""
        out['stage'] = self.stage
        out['changes_started'] = self.changes_started
        out['settings_open'] = None
        out['child_open'] = None
        if not safe(self.c):
            return
        try:
            roots = self.windows()
            out['settings_open'] = bool(self.frame and same(roots.get(self.frame.window['key']), self.frame.window))
            out['child_open'] = bool(self.child and self.child is not self.frame and
                                     same(roots.get(self.child.window['key']), self.child.window))
            if out['child_open']:
                out['child'] = P.address(self.child.window)
            elif self.frame and out['settings_open'] and self.active() != self.frame.window['key']:
                out['child_open'] = None
        except Exception:
            pass
