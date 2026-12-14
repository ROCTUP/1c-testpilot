"""Exact candidate lookup in an owned choice form, optionally using Find.

The public advanced-search reader is deliberately not a proof of uniqueness.
Here the status collection, submitted criterion, bounded data transition and
complete observed range must agree before a candidate can be accepted.
"""
from collections import Counter
from dataclasses import dataclass
import time
import uuid

import tc1c
import _field_batches as B
import _selection_proof as P
import _choice_scan as Scan
import _list_search as L
from _list_ui import check, safe


def standard_form(objects):
    forms = [o for o in objects if o.get('class') == 'ManagedForm']
    if len(forms) != 1:
        return None
    form = forms[0]
    p = (form.get('form_name') or '').split('.')
    if (len(p) in (3, 4) and p[0] in ('Справочник', 'Catalog', 'Документ', 'Document',
          'ПланВидовХарактеристик', 'ChartOfCharacteristicTypes') and p[1]
            and p[-1] in ('ФормаВыбора', 'ChoiceForm')
            and (len(p) == 3 or p[2] in ('Форма', 'Form'))):
        return form
    return None


def select_button(S, c, objects, form, *, enabled=True):
    buttons = [o for o in objects if o.get('class') == 'Button' and o.get('handle')
               and B.owner(S, o['key']) == form['key'] and not S._table_owner(o['key'])
               and o.get('name') in ('ФормаВыбрать', 'FormSelect', 'Select', 'Choose')]
    buttons = [o for o in buttons if S._cell_flag(c, S.G.CURRENT_VISIBLE, **P.address(o)) is True
               and (not enabled or S._cell_flag(c, S.G.CURRENT_ENABLE, **P.address(o)) is True)]
    if len(buttons) != 1:
        P.fail('choice_window_unconfirmed', 'No unique enabled choice confirmation belongs to the opened form.')
    return buttons[0]


def decode_status(raw, receiver):
    from guids import GET_VIEW_STATUS_ITEM_TEXTS
    start = tc1c._reply_status_offset(raw, GET_VIEW_STATUS_ITEM_TEXTS, expected_receiver=receiver)
    end = tc1c.result_end(raw)
    prefix = b'\x81\x81\x81\xe0\x4b\x23\x95' + uuid.UUID('4500381b-db30-4a10-9db4-990038032acf').bytes_le
    if start is None or end <= start or not raw.startswith(prefix, start):
        raise ValueError('Unknown view-status collection.')
    p = start + len(prefix)
    if p >= end:
        raise ValueError('Missing view-status count.')
    tag = raw[p]; p += 1
    if 0xc1 <= tag <= 0xca:
        n = tag - 0xc1
    else:
        width = {0xcb: 1, 0xcd: 2, 0xcf: 4}.get(tag)
        if width is None or p + width > end:
            raise ValueError('Invalid view-status count.')
        n = int.from_bytes(raw[p:p + width], 'little'); p += width
    if n > (end-p)//3:
        raise ValueError('Impossible view-status count.')
    result = []
    for i in range(n):
        marker = b'\xcb\x53' if not i else b'\xeb\x53'
        if not raw.startswith(marker, p):
            raise ValueError('Unknown view-status item.')
        p += len(marker)
        size, value = tc1c._text_at(raw, p)
        if not size or not isinstance(value, str) or p + size > end:
            raise ValueError('Invalid view-status text.')
        result.append(value); p += size
    if raw[p:end] != (b'\x20\x20\x20' if n else b'\x20\x20'):
        raise ValueError('Incomplete view-status collection.')
    return result


def status(S, c, table, form):
    if not S._guid_available(c, S.G.GET_VIEW_STATUS_ITEM_TEXTS):
        return None
    S._cell_window(c, S._collection_parent(form['key']))
    B.live(S, c, form)
    objects = S._search_objects(c, form['key'], strict=True)
    tables = [o for o in objects if o.get('class') == 'Table' and B.owner(S,o['key']) == form['key']]
    candidates = []
    for o in objects:
        if o.get('class') != 'Additional' or o.get('type') != 'ViewStatusRepresentation':
            continue
        owner = S._collection_parent(o['key'])
        while owner and S._key_class(owner) not in ('Table', 'ManagedForm'):
            owner = S._collection_parent(owner)
        if owner == table['key'] or owner == form['key'] and len(tables) == 1 and tables[0]['key'] == table['key']:
            candidates.append(o)
    if len(candidates) != 1 or not candidates[0].get('handle'):
        return None
    try:
        obj = candidates[0]
        r = c.send_cmd(S.G.GET_VIEW_STATUS_ITEM_TEXTS, **P.address(obj), kind='read', middle=S.RC)
        B.require_result(r)
        return decode_status(r['raw'], obj['key'])
    except (ValueError, KeyError):
        return None
    except tc1c.OperationError as exc:
        if exc.status in (8, 10, 11, 12, 13, 17):
            return None
        raise


def exact_conditions(options):
    return options.get('match') or ({options['choice_column']: options['value']} if options.get('choice_column') else None)


@dataclass
class ChoiceRange:
    reader: Scan.Reader
    evidence: Scan.Range
    scope: str
    applied: dict
    baseline: list | None
    status_items: list | None

    def report(self,match_count=None):
        result=dict(applied=dict(self.applied),scope=self.scope,complete=True)
        if match_count is not None:result['match_count']=match_count
        return result

    def incomplete(self,message,**details):
        report=self.report()
        report['complete']=False
        P.fail('choice_search_incomplete',message,complete=False,scope=self.scope,choice_search=report,**details)

    def verify_status(self):
        if self.status_items is not None:
            now = status(self.reader.S, self.reader.c, self.reader.table, self.reader.form)
            if now is None or Counter(now) != Counter(self.status_items):
                P.fail('search_state_unconfirmed', 'The search criteria changed before selecting the row.')

    def match(self, options, *, missing=False):
        rows, columns = self.evidence.rows, self.evidence.columns
        match = exact_conditions(options)
        value = options.get('value')
        if match is None:
            anchors=getattr(self.reader,'anchors',())
            if any(any(col['title'] not in r for col in anchors) for r in rows):
                self.incomplete('Specify an exact choice_column or match; not all visible choice columns are readable.')
            names = [t for t in columns if any(r.get(t) == value for r in rows)]
            if len(names) > 1:
                P.fail('ambiguous_choice_column', 'The value occurs in several columns. Specify choice_column or match.')
            match = {names[0]: value} if names else None
        if match is not None:
            try:P.check_columns(rows,columns,match)
            except B.Failure as exc:self.incomplete(str(exc),**exc.details)
            # An earlier criterion may have decorated native values. Unlike
            # our own Find, its comparison and decoration are not proved.
            # Do not classify a literal markup string as absent or present
            # solely by guessing whether those decorations are actual data.
            previous={k for k in match if k not in self.applied and any(
                s.startswith(k+': ') for s in self.baseline or [])}
            for row in rows:
                possible=all(row[k]==v or k in previous and P.plain(row[k])==v for k,v in match.items())
                if possible and any(k in previous and row[k]!=P.plain(row[k]) for k in match):
                    self.incomplete('An existing search decoration cannot be distinguished from literal cell text.')
        found = [r for r in rows if match is not None and all(r[k] == v for k,v in match.items())]
        if len(found) > 1:
            P.fail('ambiguous_choice', 'Several choice rows match exactly.', match_count=len(found), complete=True, scope=self.scope,
                   **({'choice_search':self.report(len(found))} if options.get('search_in_choice') else {}))
        if not found:
            if missing:
                return None
            P.fail('choice_not_found', 'No exact value in the confirmed choice range.', match_count=0, complete=True, scope=self.scope,
                   **({'choice_search':self.report(0)} if options.get('search_in_choice') else {}))
        return found[0]


class Search:
    def __init__(self, S, c, table, form, limit, *, baseline=None, expected_baseline=False):
        self.S, self.c, self.table, self.form, self.limit = S, c, table, form, limit
        self.reader = Scan.Reader(S,c,table,limit,grouped=True)
        self.baseline = status(S,c,table,form)
        if expected_baseline and ((self.baseline is None)!=(baseline is None) or
                                  baseline is not None and Counter(self.baseline)!=Counter(baseline)):
            P.fail('search_state_unconfirmed', 'The reopened choice has different or unreadable search criteria.')
        self.applied = {}
        self.fields = []
        self.last_before = None
        self.expected = None if self.baseline is None else list(self.baseline)

    def current_status(self):
        return status(self.S,self.c,self.table,self.form)

    def ensure_status(self):
        items = self.current_status()
        if items is None or self.expected is None or Counter(items) != Counter(self.expected):
            P.fail('search_state_unconfirmed', 'The original choice search criteria changed.')

    def action(self, action, **kw):
        check(self.c)
        remaining=min(3600.,self.c._io_deadline-time.monotonic())
        r = L.advanced(self.S,self.c,**P.address(self.table),action=action,timeout=remaining,choice_probe=True,**kw)
        self.fields=r.get('fields',self.fields)
        if not r.get('ok'):
            if (r.get('code') in ('search_field_unavailable','search_match_unavailable','search_command_unavailable')
                    and r.get('input_attempted') is False and r.get('submitted') is False and safe(self.c)
                    and (r.get('dialog_closed') is True or not r.get('dialog_opened') and r.get('stage')=='open_search')):
                self.reader.guard()
                self.ensure_status()
                return None
            P.fail(r.get('code','choice_search_incomplete'),r.get('error','The choice search failed.'), cause=r)
        return r

    def edges(self,*,raw=False):
        first = self.reader.first()
        if first is None:
            return None, None
        self.reader.move('last')
        last = self.reader.isolated()
        return tuple(P.signature(r if raw else self.reader.normalize(r)) for r in (first,last))

    def eligible(self, conditions):
        if self.baseline is None or not conditions:
            return []
        self.ensure_status()
        # Inspect the native field/compare options in the same owned dialog
        # used for submission. Opening two extra dialogs per criterion is
        # unnecessary; unsupported options are canceled before pattern input.
        eligible = []
        for field,value in conditions.items():
            if field not in self.reader.columns or not value or any(x in value for x in '\0\r\n'):
                continue
            if ': ' in field or any(item.startswith(field+': ') for item in self.baseline):
                # The status does not encode the existing comparison. Do not
                # overwrite it or pretend it is the exact criterion requested.
                continue
            eligible.append((field,value))
        return eligible

    def submit(self, field, value):
        self.ensure_status()
        before = self.edges(raw=True)
        self.ensure_status()
        label = f'{field}: {value}'
        r = self.action('search_advanced',search_field=field,text=value,match='exact',return_rows=False)
        if r is None:return False
        if not (r.get('submitted') is True and r.get('input_verified') is True and r.get('pattern') == value and r.get('match') == 'exact'):
            P.fail('search_state_unconfirmed','The requested exact search criterion was not confirmed.')
        expected = list(self.expected) + [label]
        # Observe the newly introduced status, never simply a matching old
        # label. A missing item may be delayed; a replacement is not ours.
        while True:
            check(self.c)
            items = self.current_status()
            if items is not None and Counter(items) == Counter(expected):
                break
            if items is not None and Counter(items) not in (Counter(self.expected),Counter(expected)):
                P.fail('search_state_unconfirmed','The search criteria changed unexpectedly.')
            if not safe(self.c) or time.monotonic()+.1 >= self.c._io_deadline:
                P.fail('search_state_unconfirmed','The new search criterion did not become observable.')
            time.sleep(.1)
        self.expected = expected
        self.applied[field] = value
        self.reader.highlight.add(field)
        self.last_before = before
        return True

    def consistent(self, rows):
        # Native string comparisons can return case variants. This is not our
        # matching rule; the final match below remains literal.
        return all(isinstance(row.get(k),str) and row[k].casefold()==v.casefold()
                   for row in rows for k,v in self.applied.items())

    def normalized_edges(self,edges):
        return tuple(P.signature(self.reader.normalize(dict(r))) if r is not None else None for r in edges)

    def final(self):
        if not self.applied:
            result = self.reader.read()
            if self.expected is not None:
                self.ensure_status()
            return result
        self.ensure_status()
        # Two independently bounded scans already witness the full present
        # range. Re-read a delayed/inconsistent range once again within the
        # same operation budget; never resubmit a Find to force readiness.
        for attempt in range(2):
            try:
                result = self.reader.read()
            except B.Failure as exc:
                if not (exc.details.get('truncated') and attempt == 0 and safe(self.c)):
                    raise
                # The previous broad range may still be visible after Find.
                # A bounded retry does not enlarge the scan limit.
                self.ensure_status()
            else:
                self.ensure_status()
                edges=result.raw_edges if result.raw_edges is not None else (
                    (P.signature(result.rows[0]),P.signature(result.rows[-1])) if result.rows else (None,None))
                # Compare raw boundaries AND identically normalized ones.
                # Enabling a new column normalizer is not a data transition.
                if (self.consistent(result.rows) and edges!=self.last_before
                        and self.normalized_edges(edges)!=self.normalized_edges(self.last_before)):
                    return result
            if attempt == 0 and safe(self.c):
                time.sleep(min(2.,max(0.,self.c._io_deadline-time.monotonic())))
        P.fail('search_state_unconfirmed','The new observable choice range could not be distinguished from the preceding result.',complete=False)

    def read(self, conditions):
        eligible = self.eligible(conditions)
        deferred = []
        for field,value in eligible:
            if self.applied:
                first,last = self.edges()
                if first and dict(first).get(field)==value and last and dict(last).get(field)==value:
                    deferred.append((field,value));continue
            self.submit(field,value)
        while True:
            try:
                result = self.final()
                break
            except B.Failure as exc:
                if not (exc.details.get('truncated') and deferred and safe(self.c)):
                    raise
                field,value=deferred.pop(0)
                if not self.submit(field,value) and not deferred:
                    raise
        return ChoiceRange(self.reader,result,'choice_search_results' if self.applied else 'selectable_rows',
                           dict(self.applied),self.baseline,self.expected)


def read(S,c,table,form,options,*,baseline=None,expected_baseline=False):
    if options.get('search_in_choice'):
        search = Search(S,c,table,form,options['max_rows'],baseline=baseline,expected_baseline=expected_baseline)
        try:
            return search.read(exact_conditions(options))
        except B.Failure as exc:
            exc.details.setdefault('complete',False)
            exc.details.setdefault('search_conditions',dict(search.applied))
            exc.details.setdefault('available_search_fields',search.fields)
            exc.details.setdefault('choice_search',dict(applied=dict(search.applied),complete=False,
                                    scope='choice_search_results' if search.applied else 'selectable_rows'))
            raise
    reader, evidence = Scan.read(S,c,table,options['max_rows'],grouped=standard_form([form]) is not None)
    return ChoiceRange(reader,evidence,'selectable_rows',{},None,None)
