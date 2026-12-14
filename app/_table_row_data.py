"""Fixed-schema observations of existing form-table data through Testpilot.epf.

This is not a data query or an execution interface. The processing validates
the owner and type of picture fields and reads only a fixed set of candidates.
"""
from collections import defaultdict
from decimal import Decimal, InvalidOperation
import re
import time

import _code_execution as execution
import _form_details
from _table_details import unsafe


CAPABILITY = 'table_details_v1'
STANDARD = ('ПометкаУдаления', 'Проведен', 'Предопределенный', 'ЭтоГруппа',
            'Выполнена', 'Стартован', 'Завершен')
MODES = ('list', 'hierarchical_list', 'tree')
NUMBER = re.compile(r'-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][+-]?\d+)?\Z', re.ASCII)


class Unavailable(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def invalid():
    return Unavailable('helper_protocol_error', 'The helper returned an invalid table observation.')


def number(value):
    token = value.get('number_text') if isinstance(value, dict) and set(value) == {'number_text'} else None
    try:
        if not isinstance(token, str) or len(token) > 128 or not NUMBER.fullmatch(token):
            raise ValueError
        n = Decimal(token)
        _, digits, exponent = n.as_tuple()
        if not n.is_finite() or abs(exponent) > 128 or len(digits) > 128:
            raise ValueError
        if n == 0:
            return 0
        count = len(digits)
        while count > 1 and digits[count-1] == 0:
            count -= 1
            exponent += 1
        if count > 38 or max(0, count + exponent) + max(0, -exponent) > 38:
            raise ValueError
        if exponent >= 0 and abs(n) <= 2**53-1:
            return int(n)
        text = format(n, 'f')
        return text.rstrip('0').rstrip('.') if '.' in text else text
    except (ValueError, OverflowError, InvalidOperation):
        raise Unavailable('numeric_value_unavailable', 'The exact number is unavailable.') from None


def value(record):
    kind, item = record.get('type'), record.get('value')
    if kind == 'number':
        return number(item)
    if ((kind == 'boolean' and type(item) is bool)
            or (kind == 'string' and isinstance(item, str))
            or (kind == 'null' and item is None and 'value' in record)):
        return item
    raise invalid()


class Probe:
    def __init__(self, S, c, catalog):
        self.S, self.c, self.catalog = S, c, catalog
        if S._state.get('rec_active'):
            raise Unavailable('execution_not_recordable', 'Finish scenario recording before reading additional row data.')
        try:
            self.service, _ = _form_details.available(c)
        except execution.Failure as exc:
            raise Unavailable(exc.result['code'], str(exc)) from exc
        if CAPABILITY not in self.service.get('capabilities', ()):
            raise Unavailable('helper_version_mismatch', 'The connected Testpilot processing cannot read these table details.')
        match = re.search(r'\.ManagedForm\[([^]]+)\].*\.Table\[([^]]+)\]$', catalog.key)
        if not match:
            raise Unavailable('form_unavailable', 'The table is not on an addressable managed form.')
        self.form_id, self.name = match.groups()
        self.fields = {}
        self.records = []
        self.reasons = defaultdict(list)
        self.observed = 0
        self.failure = None
        self.pictures = []
        self.view_mode = None
        self.folder_unsafe = False
        self.request_fields = set(STANDARD)

    def candidates(self):
        for field in STANDARD:
            self.fields[field] = 'standard'
        for o in self.catalog.columns:
            name = o.get('name')
            if (o.get('type') == 'PictureField' and name and self.catalog.names[name] == 1
                    and self.catalog.visible(o) is True):
                if len(self.pictures)<1000:
                    self.pictures.append(name)
                    self.request_fields.add(name)
                self.fields[name] = ('standard,picture_column_name' if name in self.fields
                                     else 'picture_column_name')

    def request(self, *, groups=False, row=False, tree=False, deadline=None):
        S,c = self.S,self.c
        pending = vars(c).get('_service_pending')
        if pending and not execution.owns_form_property_pending(c, self.service, pending):
            raise Unavailable('execution_pending', 'Recover the pending execution before reading table details.')
        group_names = [o['name'] for o in self.catalog.groups.values() if o.get('name')][:1000] if groups else []
        options = dict(form_id=self.form_id, items=[self.name], table_details=dict(
            groups=group_names, pictures=self.pictures if row else [], row_data=row, hierarchy=tree))
        try:
            with _form_details.budget(c) as expires:
                end=min(expires,deadline if deadline is not None else expires)
                for attempt in range(2):
                    timeout=_form_details.remaining(end)
                    response = execution.execute(S,c,mode='form_details',context='client',options=options,
                                                 timeout=timeout,check_permissions=False,
                                                 purpose=execution.FORM_PROPERTY_READ)
                    if response.get('code') != 'previous_execution_completed' or not pending or attempt:
                        break
        except execution.Failure as exc:
            if unsafe(c):
                raise
            raise Unavailable(exc.result['code'],str(exc)) from exc
        if not response.get('ok'):
            failure = Unavailable(response.get('code','form_details_failed'),
                                  response.get('error','Additional table data could not be read.'))
            if unsafe(c):
                raise S._CellEditFailure(str(failure), dict(code=failure.code))
            raise failure
        result = response.get('result')
        if (not isinstance(result,dict) or result.get('found') is not True
                or result.get('form_id') != self.form_id or result.get('table') != self.name
                or result.get('view_mode') not in (*MODES,None)):
            raise invalid()
        return result

    def groups(self,result):
        groups = result.get('groups')
        if not isinstance(groups, list):
            raise invalid()
        seen = set()
        info = {}
        for entry in groups:
            if not isinstance(entry,dict):
                raise invalid()
            name = entry.get('name')
            matches = [k for k,o in self.catalog.groups.items() if o.get('name') == name]
            if (len(matches) != 1 or name in seen
                    or entry.get('grouping') not in ('horizontal','vertical','in_cell',None)
                    or any(entry.get(k) is not None and type(entry[k]) is not bool
                           for k in ('show_title','show_in_header'))):
                raise invalid()
            seen.add(name)
            info[matches[0]] = {k:entry.get(k) for k in ('grouping','show_title','show_in_header')}
        return info

    def metadata(self, deadline):
        result = self.request(groups=True, deadline=deadline)
        self.catalog.group_info = self.groups(result)
        self.catalog.allocate()
        self.view_mode = result['view_mode']
        self.folder_unsafe = self.view_mode=='hierarchical_list' and result.get('has_current_parent') is not False
        return self.view_mode

    def read(self, index, *, row_data, hierarchy, deadline, groups=False):
        result = self.request(groups=groups,row=row_data,tree=hierarchy or groups,deadline=deadline)
        if self.view_mode is not None and result['view_mode'] != self.view_mode:
            raise self.S._CellEditFailure('The table view changed while reading row data.',
                                         {'code':'table_view_changed'})
        if result.get('view_mode')=='hierarchical_list' and result.get('has_current_parent') is not False:
            raise self.S._CellEditFailure('The current table folder changed during reading.',
                                         {'code':'table_view_changed'})
        row = result.get('row')
        if not isinstance(row,dict) or row.get('observed') is not True:
            raise Unavailable('row_data_unavailable','The helper could not establish the same current and selected row.')
        if groups and self.groups(result)!=self.catalog.group_info:
            from _row_search import OutputError
            raise OutputError('column_state_changed','The column grouping changed while reading the table.')
        if row_data:
            entries = row.get('fields')
            if (not isinstance(entries,list) or len(entries) != len(self.request_fields)
                    or any(not isinstance(e,dict) for e in entries)):
                raise invalid()
            by_field = {e.get('field'):e for e in entries}
            if set(by_field) != self.request_fields:
                raise invalid()
            self.observed += 1
            for field,entry in by_field.items():
                status = entry.get('status')
                if status == 'read':
                    try:
                        item = value(entry)
                    except Unavailable as exc:
                        self.reasons[field,exc.code].append(index)
                    else:
                        self.records.append(dict(index=index,field=field,type=entry['type'],value=item))
                else:
                    self.reasons[field, 'absent' if status == 'absent' else 'row_field_unavailable'].append(index)
        tree = row.get('tree')
        if not hierarchy or tree is None:
            return None
        if (not isinstance(tree,dict) or not isinstance(tree.get('id'),str) or not tree['id'].isdigit()
                or (tree.get('parent_id') is not None and
                    (not isinstance(tree['parent_id'],str) or not tree['parent_id'].isdigit()))
                or type(tree.get('child_count')) is not int or tree['child_count'] < 0
                or type(tree.get('expanded')) is not bool):
            raise invalid()
        return tree

    def presentation(self, count):
        fields = []
        errors = []
        complete = self.observed == count
        for field,source in self.fields.items():
            observed = [r['index'] for r in self.records if r['field'] == field]
            absent = self.reasons.get((field,'absent'),[])
            problems = {code:indices for (name,code),indices in self.reasons.items()
                        if name == field and code != 'absent'}
            used = set(observed) | set(absent)
            for code,indices in problems.items():
                used.update(indices)
                errors.append(dict(field=field, code=code, row_indexes=None if len(indices)==count else indices))
            unobserved = sorted(set(range(count))-used)
            if absent:
                errors.append(dict(field=field,code='absent',row_indexes=None if len(absent)==count else absent))
            if unobserved:
                errors.append(dict(field=field,code='unobserved',row_indexes=None if len(unobserved)==count else unobserved))
            complete = complete and not problems and not unobserved
            fields.append(dict(field=field,candidate_source=source,observed_count=len(observed),
                               absent_count=len(absent),error_count=sum(map(len,problems.values())),
                               unobserved_count=len(unobserved)))
        status = dict(complete=complete, observed_rows=self.observed)
        if not complete:
            status.update(code=self.failure.code if self.failure else 'row_data_incomplete',
                          error=str(self.failure) if self.failure else 'Some row data could not be observed.')
        return dict(row_data_fields=fields,row_data=self.records,row_data_errors=errors),status
