"""Typed absolute dates in the standard dynamic-list filter editor.

Never infer the 1C client's date mask from the manager's OS locale. Relative
dates are native choices and are not rewritten as absolute dates.
"""
from dataclasses import dataclass
from datetime import datetime
import re

import tc1c
import _field_batches as B
import _selection_proof as P
import _check_observation as O
from _list_ui import fail, check, same


CUSTOM = ('Произвольная дата', 'Custom date')
SEEDS = (('Начало этого дня', 'Beginning of this day'),
         ('Начало этого месяца', 'Beginning of this month'),
         ('Начало прошлого месяца', 'Beginning of last month'),
         ('Начало этой недели', 'Beginning of this week'))
MONTHS = ('January', 'February', 'March', 'April', 'May', 'June', 'July',
          'August', 'September', 'October', 'November', 'December')
MONTH_NUMBER = {m.casefold(): i+1 for i, m in enumerate(MONTHS)}
EMPTY_DATE = datetime(1, 1, 1)


def _time(hour, minute, second, meridiem=None):
    if hour is None:
        return 0, 0, 0
    h, m, s = map(int, (hour, minute, second))
    if meridiem is not None:
        if not 1 <= h <= 12:
            raise ValueError('Invalid 12-hour time.')
        h = h % 12 + (12 if meridiem.upper() == 'PM' else 0)
    return h, m, s


def parse(value):
    if type(value) is not str:
        raise ValueError('date must be a string.')
    value = value.strip()
    m = re.fullmatch(r'(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2}):(\d{2}))?', value)
    if m:
        y, mo, d = map(int, m.groups()[:3])
        result = datetime(y, mo, d, *_time(*m.groups()[3:]))
    elif m := re.fullmatch(r'(\d{1,2})\.(\d{1,2})\.(\d{4})(?: +(\d{1,2}):(\d{2}):(\d{2}))?', value):
        d, mo, y = map(int, m.groups()[:3])
        result = datetime(y, mo, d, *_time(*m.groups()[3:]))
    elif m := re.fullmatch(r'([A-Za-z]+) +(\d{1,2}), +(\d{4})(?: +(\d{1,2}):(\d{2}):(\d{2}) +(AM|PM))?', value, re.I):
        mo = MONTH_NUMBER.get(m[1].casefold())
        if mo is None:
            raise ValueError('Unrecognized English month.')
        result = datetime(int(m[3]), mo, int(m[2]), *_time(*m.groups()[3:]))
    else:
        raise ValueError('date must use YYYY-MM-DD or YYYY-MM-DDTHH:MM:SS, or an exact supported displayed date.')
    if result == EMPTY_DATE:
        raise ValueError('The empty 1C date is not an absolute date.')
    return result


@dataclass(frozen=True)
class Mask:
    separator: str
    month_first: bool
    clock: str  # date, 24h, 12h

    def parse(self, value):
        if not isinstance(value, str):
            raise ValueError('The date editor did not return text.')
        sep = re.escape(self.separator)
        pattern = rf' *(\d{{1,2}}){sep} *(\d{{1,2}}){sep}(\d{{4}})'
        if self.clock != 'date':
            pattern += r' +(\d{1,2}):(\d{2}):(\d{2})'
        if self.clock == '12h':
            pattern += r' +(AM|PM)'
        match = re.fullmatch(pattern, value.rstrip(), re.I)
        if not match:
            raise ValueError('The date text does not match the verified editor format.')
        a, b, year = map(int, match.groups()[:3])
        month, day = (a, b) if self.month_first else (b, a)
        return datetime(year, month, day, *_time(*match.groups()[3:])) if self.clock != 'date' else datetime(year, month, day)

    def format(self, value):
        a, b = (value.month, value.day) if self.month_first else (value.day, value.month)
        out = f'{a:02d}{self.separator}{b:02d}{self.separator}{value.year:04d}'
        if self.clock == 'date':
            if (value.hour, value.minute, value.second) != (0, 0, 0):
                raise ValueError('This date editor has no time component.')
            return out
        if self.clock == '12h':
            return out + f' {value.hour % 12 or 12:02d}:{value.minute:02d}:{value.second:02d} ' + ('PM' if value.hour >= 12 else 'AM')
        return out + f' {value.hour:02d}:{value.minute:02d}:{value.second:02d}'

    def displayed(self, text):
        return self.displayed_parts(text)[0]

    def displayed_parts(self, text):
        """Decode the representation without treating omitted time as midnight."""
        try:
            return parse(text), bool(re.search(r'\d{1,2}:\d{2}:\d{2}', text))
        except ValueError:
            try:
                return self.parse(text), self.clock != 'date'
            except ValueError:
                return Mask(self.separator, self.month_first, 'date').parse(text), False


def mask_candidates(buffer, displayed):
    actual = parse(displayed)
    has_time=bool(re.search(r'\d{1,2}:\d{2}:\d{2}',displayed))
    candidates = []
    for separator in ('.', '/'):
        # The dotted format is the observed Russian date format. Slash
        # order still needs independent evidence (not the host's locale).
        for month_first in ((False,) if separator == '.' else (True, False)):
            for clock in ('date', '24h', '12h'):
                mask = Mask(separator, month_first, clock)
                try:
                    observed=mask.parse(buffer)
                    if observed==actual if has_time else observed.date()==actual.date():
                        candidates.append(mask)
                except ValueError:
                    pass
    return candidates


def discover_mask(buffer, displayed):
    candidates = mask_candidates(buffer, displayed)
    if len(candidates) != 1:
        raise ValueError('The current date editor format could not be determined unambiguously.')
    return candidates[0]


def read_date_cell(S, c, table, column, expected):
    """Optional projection, backed by the actual native row, not a guessed date."""
    if column is None or expected is None:
        return None
    try:
        actual = P.current_cell(S, c, table, column['name'], raw_value=True, exact_receiver=True)
    except tc1c.OperationError as exc:
        if exc.status not in (8, 10, 11, 12, 13, 17):
            raise
        return None
    except B.Failure as exc:
        if exc.code != 'value_unavailable':
            raise
        return None
    if actual is None and expected == '':
        return ''
    if actual is None:
        return None
    if actual != expected:
        fail('list_settings_changed', 'The actual date cell disagrees with its native row.', column='date')
    return actual


def _selected(view):
    rows = P.collection(view.S, view.c, view.table, exact_receiver=True)
    if len(rows) != 1:
        fail('list_settings_changed', 'The date editor does not address one current settings row.')
    return rows[0]


def begin_owned_edit(ed,view,column,row):
    """Start our own row editor, never adopt a pre-existing one."""
    S,c=view.S,view.c
    scope=tc1c.UI_COMPOSITION.get()
    def guard(mode,*,current=False):
        view.frame.guard()
        if not same(view.ui.live(view.table),view.table) or not same(view.ui.live(column),column):
            fail('list_settings_date_editor_changed','The settings row or date editor was replaced.')
        if S._cell_flag(c,S.G.CURRENT_MODE_IS_EDIT,**P.address(view.table)) is not mode:
            fail('row_edit_pending','The date workflow cannot adopt another row editor.')
        ed.assert_selected(view,row)
        if current:
            result=c.send_cmd(S.G.GET_CURRENT_ITEM,**P.address(view.table),kind='read',middle=S.RC)
            B.require_result(result)
            if not same(O.descriptor(result['raw'],S.G.GET_CURRENT_ITEM,view.table['key']),column):
                fail('list_settings_date_editor_changed','The requested date column is no longer current.')

    def protected(guid,obj,verify,operation):
        verify()
        if scope is not None:
            with scope.final_guard(guid,obj,verify):
                return operation()
        return operation()

    mode=protected(S.G.ACTIVATE,column,lambda:guard(False),lambda:ed.column_focus(view,column))
    if mode is False:
        protected(S.G.CHANGE_ROW,view.table,lambda:guard(False,current=True),
                  lambda:ed.ui.call('change_row',view.table))
        protected(S.G.ACTIVATE,column,lambda:guard(True),
                  lambda:ed.column_focus(view,column,editing=True))
    elif mode is not True:
        fail('row_edit_pending','The date editor could not be identified.')
    # An explicit focus action can enter edit mode on some client versions.
    # It is owned only after a verified clean predecessor on the same row.
    guard(True,current=True)


def _choose_mode(ed, view, variants):
    """Verify the actual standard date menu, even when Custom is already selected."""
    col = view.columns['value']
    episode=Episode(ed,view,col)
    scope=tc1c.UI_COMPOSITION.get()
    def unchanged():
        episode.verify()
        if _selected(view)!=episode.row:
            fail('list_settings_date_editor_changed','The date mode row changed before its selection.')
    def protected(guid,verify,operation):
        verify()
        if scope is not None:
            with scope.final_guard(guid,col,verify):
                return operation()
        return operation()
    protected(view.S.G.OPEN_DROP_LIST,unchanged,lambda:view.frame.call('open_drop_list',col))
    choices = P.collection(view.S, view.c, col, choices=True, exact_receiver=True)
    texts = [r['text'] for r in choices]
    custom = [t for t in texts if t in CUSTOM]
    relative = [t for t in texts if any(t in seed for seed in SEEDS)]
    wanted = [t for t in texts if t in variants]
    if len(custom) != 1 or not relative or len(wanted) != 1:
        protected(view.S.G.CLOSE_DROP_LIST,unchanged,lambda:view.frame.call('close_drop_list',col))
        fail('list_settings_date_unavailable', 'The value editor has no unique standard date choice.', available_choices=texts)
    actual = wanted[0]
    def verify_choice():
        unchanged()
        if P.collection(view.S,view.c,col,choices=True,exact_receiver=True)!=choices:
            fail('list_settings_changed','The date mode choices changed before selection.')
    ed.ui.mutate(lambda:protected(view.S.G.CHOOSE_FROM_DROP_LIST,verify_choice,
        lambda:view.frame.call('choose_from_drop_list',col,value=texts.index(actual))))
    mode=view.S._cell_flag(view.c,view.S.G.CURRENT_MODE_IS_EDIT,**P.address(view.table))
    if mode is True:
        episode.finish(expected_value=actual)
    elif mode is False:
        episode.verify(mode=False,expected_value=actual)
    else:
        fail('list_settings_date_editor_changed','The date mode editor state is unknown.')
    if view.cell(col) != actual:
        fail('list_settings_date_unconfirmed', 'The selected date mode was not confirmed.')
    return actual


class Episode:
    """Ownership of a date-cell editor opened by this operation, not global pending text."""
    def __init__(self, ed, view, column):
        self.ed, self.view, self.column = ed, view, column
        self.S, self.c = view.S, view.c
        view.guard()
        self.row = _selected(view)
        changed_titles={column['title']}
        if same(column,view.columns['value']) and 'date' in view.columns:
            # Choosing the mode may recompute Date. In the Date editor,
            # however, Value must remain the independently verified Custom
            # date mode for the entire editor episode.
            changed_titles.add(view.columns['date']['title'])
        self.fixed = {k: v for k, v in self.row.items() if k not in changed_titles}
        begin_owned_edit(ed,view,column,view.current(self.row))
        self.verify()

    def buffer(self):
        r = self.c.send_cmd(self.S.G.GET_EDIT_TEXT, **P.address(self.column), kind='read', middle=self.S.RS)
        B.require_result(r)
        return O.scalar(r['raw'], self.S.G.GET_EDIT_TEXT, self.column['key'], self.column.get('type'))

    def verify(self, *, mask=None, wanted=None, unchanged_buffer=None, mode=True, expected_value=None):
        view, S, c = self.view, self.S, self.c
        view.frame.guard()
        if not same(view.ui.live(view.table), view.table) or not same(view.ui.live(self.column), self.column):
            fail('list_settings_date_editor_changed', 'The original date editor was replaced.')
        reply = c.send_cmd(S.G.GET_CURRENT_ITEM, **P.address(view.table), kind='read', middle=S.RC)
        B.require_result(reply)
        current = O.descriptor(reply['raw'], S.G.GET_CURRENT_ITEM, view.table['key'])
        if not same(current, self.column) or S._cell_flag(c, S.G.CURRENT_MODE_IS_EDIT, **P.address(view.table)) is not mode:
            fail('list_settings_date_editor_changed', 'The date cell is no longer the current editor.')
        raw = _selected(view)
        if any(raw.get(k) != v for k, v in self.fixed.items()):
            fail('list_settings_date_editor_changed', 'The original settings row changed during date input.')
        for name, col in view.columns.items():
            if col['title'] not in self.fixed:
                continue
            value = view.cell(col)
            if value != self.fixed[col['title']] and not (value is None and self.fixed[col['title']] == ''):
                fail('list_settings_date_editor_changed', 'The current settings row no longer matches the date editor.')
        if unchanged_buffer is not None and self.buffer() != unchanged_buffer:
            fail('list_settings_date_editor_changed', 'The control date editor buffer changed.')
        if expected_value is not None and view.cell(view.columns['value'])!=expected_value:
            fail('list_settings_date_editor_changed','The selected date mode no longer belongs to the original editor.')
        if mask is not None:
            try:
                match = mask.parse(self.buffer()) == wanted
            except ValueError:
                match = False
            if not match:
                fail('list_settings_date_unconfirmed', 'The date editor buffer does not contain the requested date.')

    def finish(self, mask=None, wanted=None, *, cancel=False, unchanged_buffer=None, expected_value=None):
        # Check directly before the action frame, after the general Scope
        # receiver checks. Its matching commit must not have an intervening RPC.
        from _minor_ui import pair
        scope = tc1c.UI_COMPOSITION.get()
        S, c, view = self.S, self.c, self.view
        def verify():
            self.verify(mask=mask, wanted=wanted, unchanged_buffer=unchanged_buffer,expected_value=expected_value)
        def mutation():
            verify()
            if scope is not None:
                with scope.final_guard(S.G.END_EDIT_ROW, view.table, verify):
                    return pair(S, c, S.G.END_EDIT_ROW, view.table, middle=b'\xe2' if cancel else S.RS)
            return pair(S, c, S.G.END_EDIT_ROW, view.table, middle=b'\xe2' if cancel else S.RS)
        self.ed.ui.mutate(mutation)
        view.guard()


def write(ed, view, date):
    target = parse(date)
    column = view.columns.get('date')
    if column is None or view.S._table_owner(column['key']) != view.table['key']:
        fail('list_settings_date_unavailable', 'This settings table has no verified Date column.')
    before = view.cell(column)
    if not before:
        # Seed only a new, unapplied filter row. The platform carries the
        # computed sample over when Custom date is selected.
        _choose_mode(ed, view, SEEDS[0])
    custom = _choose_mode(ed, view, CUSTOM)
    try:
        for attempt in range(len(SEEDS)):
            sample = view.cell(column)
            episode = Episode(ed, view, column)
            episode.verify(expected_value=custom)
            buffer = episode.buffer()
            candidates = mask_candidates(buffer, sample)
            if len(candidates) == 1:
                mask = candidates[0]
                break
            # A month/day collision on a known date mask is resolvable using
            # another actual, non-applied standard relative date. Cancel
            # only the unchanged probe editor, with its original witness.
            if len(candidates) < 2 or attempt + 1 == len(SEEDS):
                raise ValueError('The current date editor format could not be determined unambiguously.')
            episode.finish(cancel=True, unchanged_buffer=buffer,expected_value=custom)
            _choose_mode(ed, view, SEEDS[attempt+1])
            custom = _choose_mode(ed, view, CUSTOM)
        text = mask.format(target)
    except ValueError as exc:
        fail('list_settings_date_format_unavailable', str(exc), displayed_date=sample)
    def input_date():
        # The column handle alone cannot identify the settings row: another
        # row may have become its editor since reading the format sample.
        def verify():
            episode.verify(unchanged_buffer=buffer,expected_value=custom)
        verify()
        scope=tc1c.UI_COMPOSITION.get()
        if scope is not None:
            with scope.final_guard(view.S.G.INPUT_TEXT,column,verify):
                return view.frame.call('input_text',column,text=text,finish=False)
        return view.frame.call('input_text',column,text=text,finish=False)
    ed.ui.mutate(input_date)
    episode.verify(mask=mask,wanted=target,expected_value=custom)
    episode.finish(mask,target,expected_value=custom)
    verify_committed(ed, view, target, mask, custom)
    return target, mask, custom


def display_proof(mask,visible,target):
    """True: complete matching representation; False: known conflict; None: incomplete."""
    try:
        observed, has_time = mask.displayed_parts(visible)
    except ValueError:
        return None
    if observed.date()!=target.date() or (has_time or mask.clock=='date') and observed!=target:
        return False
    return True if has_time or mask.clock=='date' else None


def verify_committed(ed, view, target, mask, custom):
    column = view.columns['date']
    if view.cell(view.columns['value']) != custom:
        fail('list_settings_date_unconfirmed', 'The date is no longer in Custom date mode.')
    visible = view.cell(column)
    if not visible:
        fail('list_settings_date_unconfirmed', 'The committed date cell is unavailable.')
    confirmed=display_proof(mask,visible,target)
    if confirmed is False:
        fail('list_settings_date_unconfirmed', 'The committed date cell disagrees with the requested date.', actual=visible)
    if confirmed is not True:
        # A display format may omit time. Reopen only our saved cell and
        # cancel that new readback editor, never a user's existing editor.
        back = Episode(ed, view, column)
        back.verify(mask=mask,wanted=target,expected_value=custom)
        back.finish(mask,target,cancel=True,expected_value=custom)
        if view.cell(view.columns['value']) != custom or view.cell(column) != visible:
            fail('list_settings_date_unconfirmed', 'The date changed during editor verification.')

