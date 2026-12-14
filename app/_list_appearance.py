"""Native conditional appearance editors of standard dynamic-list settings."""
import hashlib
import json
import re
import uuid
import tc1c

import _field_batches as B
import _list_settings as L
import _selection_proof as P
from _list_settings_advanced import view_for, values, unique_index, check_limit
from _list_settings_tree import View, raw_sequence, checkbox
from _list_ui import fail, check, safe, same, error


FULL_FORM = 'kDCSSConditionalAppearanceItemSysFormName'
PARAMETERS = {
    'background_color': ('Цвет фона', 'Background color'),
    'text_color': ('Цвет текста', 'Text color'),
    'font': ('Шрифт', 'Font'),
    'horizontal_position': ('Горизонтальное положение', 'Horizontal position'),
    'format': ('Формат', 'Format'),
    'highlight_negative': ('Выделять отрицательные', 'Highlight negative values'),
    'mark_unfilled': ('Отметка незаполненного', 'Unfilled mark'),
    'text': ('Текст', 'Text'),
    'visibility': ('Видимость', 'Visibility'),
    'accessibility': ('Доступность', 'Accessibility'),
    'show': ('Отображать', 'Show'),
    'multiple_values_separator': ('Разделитель множественных значений', 'Separator of multiple values'),
}
POSITION = {
    'left': ('Прижать влево', 'Align left'), 'center': ('Центрировать', 'Center', 'Align center'),
    'right': ('Прижать вправо', 'Align right'), 'justify': ('По ширине', 'Justify'),
    'auto': ('Автоматически', 'Automatically', 'Auto'),
}
BOOL = {True: ('Да', 'Yes'), False: ('Нет', 'No')}
COLOR = {'background_color', 'text_color'}
FONT_FIELDS = dict(family='FaceName', size='Height', bold='BoldStyle', italic='ItalicStyle',
                   underline='UnderlineStyle', strikeout='StrikeOutStyle', scale='Scale', charset='FontCharSet')
STYLE_NAMES = {'bold': ('полужирный', 'bold'), 'italic': ('наклонный', 'italic'),
               'underline': ('подчеркнутый', 'underlined', 'underline'),
               'strikeout': ('зачеркнутый', 'strikeout', 'strikethrough', 'struck out')}


def parameter_name(title):
    return next((k for k, names in PARAMETERS.items() if title in names), None)


def number(s):
    return int(s) if isinstance(s, str) and re.fullmatch(r'[0-9]+', s) else None


def font_consistent(summary, props):
    """Reject contradictions in known native summaries; values come from the dialog."""
    if not isinstance(summary, str) or not props.get('family'):
        return False
    chunks = summary.split(', ')
    pieces = {v.casefold() for v in chunks[1:]}
    family = props['family'].strip('<>')
    first = re.sub(r'^(?:стиль|style):\s*', '', chunks[0], flags=re.I)
    if family != first:
        return False
    scales = [int(v[:-1]) for v in chunks[1:] if re.fullmatch(r'\d+%', v)]
    sizes = [int(v) for v in chunks[1:] if re.fullmatch(r'\d+', v)]
    if scales and scales != [props['scale']] or sizes and sizes != [props['size']]:
        return False
    for key, labels in STYLE_NAMES.items():
        if pieces.intersection(labels) and props[key] is not True:
            return False
    return all(v is not None for v in props.values())


class Appearance:
    def __init__(self, editor):
        self.ed = editor
        self.ui, self.S, self.c = editor.ui, editor.S, editor.c
        self.prepared = None

    def parent(self):
        return self.ed.section('conditional_appearance')[0]

    def full(self, parent, *, add=False, rows=None, index=None):
        frame = parent.frame
        if add:
            button = frame.one(parent.table['name']+'Добавить', 'Button')
        else:
            self.ed.column_focus(parent, parent.columns['appearance'], editing=False)
            self.ed.assert_ordinal(parent, rows, index, parent.columns['appearance'])
            button = frame.one(parent.table['name']+'Изменить', 'Button')
        return self.ui.open_dialog(frame, lambda: frame.call('click', button), (FULL_FORM,),
            (('Appearance', 'Table'), ('Filter', 'Table'), ('Fields', 'Table'), ('AppearancePage', 'Group'),
             ('FilterPage', 'Group'), ('FieldsPage', 'Group'), ('OK', 'Button'), ('FormCancel', 'Button')))

    def partial(self, parent, part, rows, index):
        # 8.3: opening the existing composite cell directly with ChangeRow
        # can block until a modal closes. Enter via the simple checkbox.
        row = rows[index]
        if sum(r.raw == row.raw for r in rows) > 1:
            # The 8.3 inline editor exposes only identical displayed
            # summaries here. Traversing to prove the ordinal would leave
            # the very editor we need. Do not attach another rule's details
            # or a writable revision to this indistinguishable occurrence.
            fail('ambiguous_settings_row', 'The inline editor cannot distinguish identical rule summaries. Read the summary or replace all rules explicitly.')
        self.ed.column_focus(parent, parent.columns['enabled'], editing=False)
        self.ed.assert_ordinal(parent, rows, index, parent.columns['enabled'])
        parent.frame.call('click', parent.frame.one(parent.table['name']+'Изменить', 'Button'))
        if self.S._cell_flag(self.c, self.S.G.CURRENT_MODE_IS_EDIT, **P.address(parent.table)) is not True:
            fail('row_edit_pending', 'The standard rule row editor did not open.')
        name, column, required = {
            'parameters': ('DCSParametersForm', 'appearance', (('Data', 'Table'),)),
            'filters': ('DCSFilterForm', 'condition', (('Data', 'Table'), ('FilterAvailableFields', 'Table'))),
            'fields': ('DCSAppearanceFieldsForm', 'fields', (('Data', 'Table'), ('AppearanceFieldsAvailableFields', 'Table'))),
        }[part]
        try:
            return self.ui.open_dialog(parent.frame, lambda: self.ed.start_in_editor(parent, parent.columns[column], row),
                (name,), (*required, ('OK', 'Button'), ('Cancel', 'Button')))
        except B.Failure as exc:
            # On actual 8.3 DCS rows with a nonempty Presentation (e.g.
            # standard UT order formatting), activating the compound cell
            # ends the inline editor and focuses Presentation instead. All
            # the cells still claim visible/enabled in protocol properties.
            # Do not clear that application-defined caption to read a rule.
            if exc.code == 'list_settings_changed' and row.values.get('presentation') and self.ui.child is None and safe(self.c):
                parent.frame.guard()
                current = self.ui.call('get_current_item', parent.table).get('item', [])
                mode = self.S._cell_flag(self.c, self.S.G.CURRENT_MODE_IS_EDIT, **P.address(parent.table))
                if mode is False and len(current) == 1 and same(current[0], parent.columns['presentation']):
                    self.ed.assert_selected(parent, row)
                    if raw_sequence(parent.read()) == raw_sequence(rows):
                        fail('appearance_details_unavailable',
                             'The native editor displays the rule presentation instead of its compound cells. The summary is readable, but detailed editing cannot be verified.')
            raise

    def close_rule(self, frame, parent, *, apply=False):
        cancel = 'FormCancel' if frame.form.get('form_name') == FULL_FORM else 'Cancel'
        frame.close('OK' if apply else cancel, parent.frame)
        self.ed.finish_row(parent)

    def part_view(self, frame, part):
        full = frame.form.get('form_name') == FULL_FORM
        if full:
            page, name = {'parameters': ('AppearancePage', 'Appearance'), 'filters': ('FilterPage', 'Filter'),
                          'fields': ('FieldsPage', 'Fields')}[part]
            frame.activate(frame.one(page, 'Group'))
            frame.refresh()
        else:
            name = 'Data'
        view = view_for(frame, name, part)
        view.prepare()
        if part == 'parameters':
            return view, None, None
        available = 'FilterAvailableFields' if part == 'filters' else 'AppearanceFieldsAvailableFields'
        return view, view_for(frame, available, 'available'), frame.one(available+'Выбрать', 'Button')

    def read_native(self, frame, kind):
        def read(name):
            return frame.call('get_text', frame.one(name, 'EditField')).get('text')
        if kind in COLOR:
            result = [number(read(n)) for n in ('RedEdit', 'GreenEdit', 'BlueEdit')]
            if any(v is None or not 0 <= v <= 255 for v in result):
                fail('appearance_value_unconfirmed', 'The native RGB value is unavailable.')
            return result
        result = {}
        for k, name in FONT_FIELDS.items():
            actual = read(name)
            result[k] = (number(actual) if k in ('size', 'scale') else
                         checkbox(actual) if k in STYLE_NAMES else actual)
        return result

    def open_value(self, view, kind):
        value = view.columns['value']
        chosen = view.selected()
        if len(chosen) != 1:
            fail('list_settings_changed', 'The native parameter does not address one current row.')
        row = view.current(chosen[0])
        self.ed.begin_simple_edit(view, value, row)
        names = ('RedEdit', 'GreenEdit', 'BlueEdit') if kind in COLOR else tuple(FONT_FIELDS.values())
        return self.ui.open_dialog(view.frame, lambda: self.ed.start_in_editor(view, value, row), (),
                                    (*[(n, 'EditField') for n in names], ('OkButton', 'Button'),
                                     ('CancelButton', 'Button')), native=True)

    def native_value(self, view, kind):
        frame = self.open_value(view, kind)
        value = self.read_native(frame, kind)
        frame.close('CancelButton', view.frame)
        self.ed.finish_row(view)
        return value

    def native_text(self, frame, name, value):
        field = frame.one(name, 'EditField')
        self.native_ready(frame, field)
        actual = frame.call('get_text', field).get('text')
        if actual != str(value):
            self.ui.mutate(lambda: frame.call('input_text', field, text=str(value)))
        if frame.call('get_text', field).get('text') != str(value):
            fail('appearance_value_unconfirmed', f'The native setting {name} did not accept its value.')

    def native_check(self, frame, name, value):
        field = frame.one(name, 'EditField')
        current = B.checkbox_state(frame.call('get_text', field).get('text'))
        if current is None:
            fail('appearance_parameter_unavailable', f'The native style {name} is unavailable.')
        if current is not value:
            self.native_ready(frame, field)
            # Native font styles are represented as LabelField, not normal
            # managed-form checkboxes. Do not relax B.apply_checkbox globally.
            self.ui.mutate(lambda: frame.call('set_check', field))
        if B.checkbox_state(frame.call('get_text', field).get('text')) is not value:
            fail('appearance_value_unconfirmed', f'The native style {name} was not confirmed.')

    def native_ready(self, frame, field):
        frame.refresh()
        actual = frame.one(field['name'], 'EditField')
        if not same(actual, field):
            fail('list_settings_changed', 'The native parameter control changed.')
        try:
            enabled = self.S._cell_flag(self.c, self.S.G.CURRENT_ENABLE, **P.address(field))
        except tc1c.OperationError as exc:
            # Ordinary native RGB/font controls are reported as LabelField.
            # On 8.3 the availability method itself returns status 10, while
            # InputText/SetCheck and GetDisplayedText work. Only these exact
            # controls in our verified native editor may attempt the edit;
            # the real command and readback must both succeed.
            if (exc.status == 10 and frame.form.get('class') == 'UnmanagedForm' and
                    field.get('type') == 'LabelField' and field['name'] in
                    set(FONT_FIELDS.values()) | {'RedEdit', 'GreenEdit', 'BlueEdit'}):
                return
            raise
        if enabled is not True:
            fail('appearance_parameter_unavailable', f'The native setting {field["name"]} is disabled or unavailable.')

    def font_family(self, frame, family):
        # Prove that the exact family is offered by the native font list. A
        # typed string alone can be silently resolved to a different font.
        table = frame.one('AbsFontList', 'Table')
        cols = [o for o in frame.objects if o.get('class') == 'EditField' and
                self.S._table_owner(o['key']) == table['key']]
        if len(cols) != 1:
            fail('appearance_parameter_unavailable', 'The native font choices are unavailable.')
        col = cols[0]
        # AbsFontList always retains a selected row; unselect/scan markers
        # used for editable settings tables do not apply to it. Unlike the
        # DCS field tree, this native list supports GotoRow by its caption.
        frame.call('goto_first_row', table)
        found = frame.call('goto_row', table, column=col['title'], value=family)
        actual = P.current_cell(self.S, self.c, table, col['name'], raw_value=True, exact_receiver=True)
        selected = P.collection(self.S, self.c, table, exact_receiver=True)
        face = frame.call('get_text', frame.one('FaceName', 'EditField')).get('text')
        if (found.get('found') is not True or actual != family or face != family or
                len(selected) != 1 or selected[0].get(col['title']) != family):
            fail('appearance_parameter_unavailable', 'The exact font family is not offered by the native font list.', family=family)

    def write_native(self, view, kind, wanted, original_witness=None):
        frame = self.open_value(view, kind)
        original = self.read_native(frame, kind)
        if original_witness is not None and original != original_witness:
            fail('list_settings_changed', 'The native parameter changed after preflight.', parameter=kind)
        if kind in COLOR:
            for name, value in zip(('RedEdit', 'GreenEdit', 'BlueEdit'), wanted):
                self.native_text(frame, name, value)
            expected = wanted
        else:
            desired = wanted.model_dump(exclude_unset=True) if isinstance(wanted, L.Font) else dict(wanted)
            expected = dict(original, **desired)
            if 'family' in desired and desired['family'] != original['family']:
                self.font_family(frame, desired['family'])
            # A family change may reset unrelated style fields. Preserve all
            # observed properties, unless the user explicitly replaced them.
            for name in ('size', 'scale'):
                if expected[name] is not None:
                    self.native_text(frame, FONT_FIELDS[name], expected[name])
            for name in STYLE_NAMES:
                if expected[name] is not None:
                    self.native_check(frame, FONT_FIELDS[name], expected[name])
        if self.read_native(frame, kind) != expected:
            fail('appearance_value_unconfirmed', 'The native parameter editor does not contain the requested value.')
        frame.close('OkButton', view.frame)
        self.ed.finish_row(view)
        summary = view.cell(view.columns['value'])
        readback = self.native_value(view, kind)
        if readback != expected or not self.native_consistent(kind, summary, readback):
            fail('appearance_value_unconfirmed', 'The reopened native parameter disagrees with the requested value.',
                 parameter=kind, value=summary, actual=readback)
        return expected

    @staticmethod
    def native_consistent(kind, summary, props):
        if kind in COLOR:
            return isinstance(summary, str) and bool(re.fullmatch(r'\d+\s*,\s*\d+\s*,\s*\d+', summary)) and [int(v.strip()) for v in summary.split(',')] == props
        return font_consistent(summary, props)

    def parameters(self, view, partial=None, budget=None):
        rows = view.read()
        detail = [dict(parameter=parameter_name(r.values['title']), **r.values) for r in rows]
        native, complete = {}, True
        result = dict(parameters=detail, raw_parameters=raw_sequence(rows), native=native, complete=False)
        if partial is not None:
            partial.update(result)
        if budget is not None and len(rows) >= budget:
            result['_truncated'] = True
            return result
        for i, row in enumerate(rows):
            title = row.values['title']
            kind = parameter_name(title)
            enabled = checkbox(row.values['enabled'])
            if kind is None or enabled is None:
                complete = False
            if enabled is True and kind in COLOR | {'font'}:
                view.position(rows, i)
                props = self.native_value(view, kind)
                native[kind] = props
                if not self.native_consistent(kind, row.values['value'], props):
                    complete = False
        if native and raw_sequence(view.read()) != raw_sequence(rows):
            fail('list_settings_changed', 'Reading parameters changed the appearance editor.')
        result['complete'] = complete
        return result

    def write_parameters(self, view, model, baseline=None):
        if model is None:
            return {}
        before = view.read()
        if baseline is not None and raw_sequence(before) != baseline['raw_parameters']:
            fail('list_settings_changed', 'The parameter rows changed after preflight.')
        original_native = (baseline or {}).get('native', {})
        verified_native = {}
        for key in PARAMETERS:
            if key not in model.model_fields_set:
                continue
            wanted = getattr(model, key)
            indexes = [i for i, r in enumerate(before) if r.values['title'] in PARAMETERS[key]]
            if len(indexes) != 1:
                fail('appearance_parameter_unavailable', f'The native parameter {key} is unavailable.',
                     available_parameters=[r.values['title'] for r in before])
            index = indexes[0]
            view.position(before, index)
            native_expected = None
            if wanted is not None:
                if key in COLOR | {'font'}:
                    native_expected = self.write_native(view, key, wanted, (original_native or {}).get(key))
                elif key == 'horizontal_position':
                    self.ed.choice(view, 'value', POSITION[wanted])
                elif type(wanted) is bool:
                    self.ed.choice(view, 'value', BOOL[wanted])
                else:
                    self.ed.text(view, 'value', wanted)
            edited = self.ed.observe_edit(view, before, index) if wanted is not None else before
            if (len(edited) != len(before) or edited[index].values['title'] != before[index].values['title'] or
                    raw_sequence(edited[:index]+edited[index+1:]) != raw_sequence(before[:index]+before[index+1:])):
                fail('list_settings_changed', 'The parameter row changed during editing.')
            flag_changed = B.checkbox_state(edited[index].values['enabled']) is not (wanted is not None)
            if flag_changed:
                view.position(edited, index)
                self.ed.enabled(view, wanted is not None)
                after = self.ed.observe_edit(view, edited, index)
            else:
                after = edited
            if (len(before) != len(after) or raw_sequence(before[:index]+before[index+1:]) !=
                    raw_sequence(after[:index]+after[index+1:]) or after[index].values['title'] != before[index].values['title']
                    or B.checkbox_state(after[index].values['enabled']) is not (wanted is not None)
                    or wanted is None and after[index].values['value'] != before[index].values['value']):
                fail('appearance_value_unconfirmed', 'Changing the parameter unexpectedly changed other settings.')
            actual = after[index].values['value']
            if wanted is not None:
                if key in COLOR | {'font'}:
                    if flag_changed:
                        view.position(after, index)
                        props = self.native_value(view, key)
                    else:
                        # write_native already reopened and checked every
                        # property; no further value/flag edit intervened.
                        props = native_expected
                    verified = props == native_expected and self.native_consistent(key, actual, props)
                elif key == 'horizontal_position':
                    verified = actual in POSITION[wanted]
                elif type(wanted) is bool:
                    verified = B.checkbox_state(actual) is wanted
                else:
                    verified = actual == wanted
                if not verified:
                    fail('appearance_value_unconfirmed', 'The parameter changed when enabling it.', parameter=key, actual=actual)
                if native_expected is not None:
                    verified_native[key] = native_expected
            before = after
        if raw_sequence(view.read()) != raw_sequence(before):
            fail('list_settings_changed', 'The final parameter range differs from the verified edits.')
        return dict(raw_parameters=raw_sequence(before), native=verified_native)

    def read_part(self, frame, part, partial=None, budget=None, *, rule_index=None):
        view, _, _ = self.part_view(frame, part)
        if part == 'parameters':
            return self.parameters(view, partial, budget)
        if part == 'filters':
            if rule_index is not None:
                self.ed.verify_saved_dates(view,rule_index)
            nodes, rows = self.ed.filter_state(view)
            return dict(filters=nodes, raw_filters=[dict(row=r.raw, parent_id=n['parent_id']) for n,r in zip(nodes, rows)],
                        filter_complete=view.hierarchy_complete)
        rows = view.read()
        return dict(fields=values(rows), raw_fields=raw_sequence(rows))

    def write_part(self, frame, part, options, baseline=None, *, rule_index=None):
        view, available, button = self.part_view(frame, part)
        if part == 'parameters':
            return self.write_parameters(view, options, baseline)
        elif options is not None:
            if part == 'filters':
                return dict(raw_filters=self.ed.write_filters(view, available, button, options, replace=True,
                                                               baseline=(baseline or {}).get('raw_filters'),date_owner=rule_index))
            else:
                rows = view.read()
                if baseline is not None and raw_sequence(rows) != baseline['raw_fields']:
                    fail('list_settings_changed', 'The formatted fields changed after preflight.')
                rows = self.ed.delete_flat(view, rows=rows)
                for entry in options:
                    _, rows = self.ed.add_flat(view, available, button, entry, 'fields', rows)
                return dict(raw_fields=raw_sequence(rows))
        return {}

    @staticmethod
    def verify_part(written, observed):
        for key, value in written.items():
            if key == 'native':
                if any(observed.get('native', {}).get(k) != v for k,v in value.items()):
                    fail('appearance_value_unconfirmed', 'A native parameter changed after its verified edit.')
            elif observed.get(key) != value:
                fail('appearance_value_unconfirmed', 'A rule part changed after its verified edit.')

    def is85(self):
        return self.S._ver_tuple(self.c.platform_version or self.c.DEFAULT_VER) >= (8, 5, 1)

    def details(self, parent, rows, index, *, changes=None, partial=None, detail_budget=None, baseline=None):
        detail = {} if partial is None else partial
        parts = ('parameters', 'filters', 'fields')
        written_parts = {}
        limit_error = None
        def read_part(frame, part):
            nonlocal limit_error
            try:
                owner={'rule_index':index} if part=='filters' and self.ed.date_checks.get(index) else {}
                detail.update(self.read_part(frame, part, detail, detail_budget if part == 'parameters' else None,**owner))
                self.verify_part(written_parts.get(part, {}), detail)
            except B.Failure as exc:
                if changes is not None or exc.code != 'list_settings_limit' or not safe(self.c) or self.ui.child is not frame:
                    raise
                if detail_budget is None:
                    limit_error = exc
                detail['_truncated'] = True
            total = sum(len(detail.get(k, ())) for k in ('parameters','filters','fields','native'))
            # A filter root always exists after the parameters. Formatted
            # fields, by contrast, may be empty; prove that last part before
            # declaring a budget exhausted at equality.
            if detail_budget is not None and (total > detail_budget or total == detail_budget and part == 'parameters'):
                detail['_truncated'] = True
            return detail.get('_truncated', False)
        # Each partial editor is owned separately. 8.5 uses the full editor
        # opened with its standard Change button, never ChangeRow.
        if self.is85():
            parent.position(rows, index)
            frame = self.full(parent, rows=rows, index=index)
            for part in parts:
                if changes is not None and part in changes:
                    written_parts[part] = self.write_part(frame, part, changes[part], baseline,rule_index=index)
                if read_part(frame, part):
                    break
            self.close_rule(frame, parent, apply=changes is not None)
        else:
            for part in parts:
                parent.position(rows, index)
                frame = self.partial(parent, part, rows, index)
                change = changes is not None and part in changes
                if change:
                    written_parts[part] = self.write_part(frame, part, changes[part], baseline,rule_index=index)
                truncated = read_part(frame, part)
                self.close_rule(frame, parent, apply=change)
                after = parent.read()
                if len(after) != len(rows) or raw_sequence(after[:index]+after[index+1:]) != raw_sequence(rows[:index]+rows[index+1:]):
                    fail('list_settings_changed', 'Editing one rule changed another appearance row.')
                if not change and after[index] != rows[index]:
                    fail('list_settings_changed', 'Reading an existing rule changed its summary.')
                rows = after
                if truncated:
                    break
        if limit_error is not None:
            raise limit_error
        detail['complete'] = detail.get('complete', False) and detail.get('filter_complete', False) and not detail.get('_truncated')
        return detail

    def summary(self):
        parent = self.parent()
        rows = parent.read()
        check_limit(rows, self.ed.limit)
        return parent, rows

    def revision(self, rows, index, detail):
        if not detail.get('complete', False):
            return None
        generation = getattr(self.c, '_list_settings_generation', None)
        if not generation:
            generation = self.c._list_settings_generation = uuid.uuid4().hex
        payload = dict(generation=generation, source=P.address(self.ui.target), index=index,
                       summary=raw_sequence(rows), detail=detail)
        return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True,
                                         separators=(',', ':')).encode('utf-8')).hexdigest()

    def witnesses(self, indices=None):
        parent, rows = self.summary()
        indexes = range(len(rows)) if indices is None else indices
        result = {}
        total = 0
        for i in indexes:
            if not 0 <= i < len(rows):
                fail('list_settings_rule_unavailable', 'rule_index is outside the conditional appearance table.')
            if not self.is85() and sum(r.raw == rows[i].raw for r in rows) > 1:
                if self.ed.date_checks.get(i):
                    fail('appearance_value_unconfirmed','The rule containing the requested date is no longer distinguishable.')
                # An unrelated indistinguishable inline rule is still part
                # of the exact ordered summary witness. It has no writable
                # detailed revision, but must not prevent updating a unique
                # rule elsewhere in the same list.
                result[i] = dict(complete=False, summary_only=True)
                continue
            try:
                detail = self.details(parent, rows, i)
            except B.Failure as exc:
                if exc.code != 'appearance_details_unavailable':
                    raise
                result[i] = dict(complete=False, summary_only=True)
                continue
            if raw_sequence(parent.read()) != raw_sequence(rows):
                fail('list_settings_changed', 'Reading an appearance rule changed its parent table.')
            result[i] = detail
            total += sum(len(detail.get(k, ())) for k in ('parameters','filters','fields','native'))
            if total > 10000:
                fail('list_settings_limit', 'The rule verification exceeds the settings detail budget.')
        return parent, rows, result

    @staticmethod
    def distinguishable(rows, details, i):
        if not details[i].get('complete'):
            return False
        for j, row in enumerate(rows):
            if i != j and row.raw == rows[i].raw:
                if j not in details or not details[j].get('complete') or details[j] == details[i]:
                    return False
        return True

    def read(self, rule_index=None):
        parent, rows = self.summary()
        if rule_index is not None and not 0 <= rule_index < len(rows):
            fail('list_settings_rule_unavailable', 'rule_index is outside the conditional appearance table.')
        details = {}
        total = 0
        limited = False
        failure = None
        indices = range(len(rows)) if rule_index is None else [rule_index]
        for i in indices:
            if total >= self.ed.limit:
                limited = True
                break
            detail = {}
            try:
                self.details(parent, rows, i, partial=detail, detail_budget=self.ed.limit-total)
                if raw_sequence(parent.read()) != raw_sequence(rows):
                    fail('list_settings_changed', 'Reading an appearance rule changed its parent table.')
            except Exception as exc:
                failure = error(self.c, exc)
                limited = failure.get('code') == 'list_settings_limit'
                if detail or failure.get('code') == 'appearance_details_unavailable':
                    detail['complete'] = False
                    details[i] = detail
                    total += sum(len(detail.get(k, ())) for k in ('parameters','filters','fields','native'))
                    if total > self.ed.limit:
                        limited = True
                        break
                if failure.get('code') == 'appearance_details_unavailable' and rule_index is None:
                    continue
                break
            details[i] = detail
            if detail.pop('_truncated', False):
                limited = True
                break
            total += sum(len(detail.get(k, ())) for k in ('parameters','filters','fields','native'))
            if total > self.ed.limit:
                limited = True
                break
        result = dict(conditional_appearance=[], appearance_parameters=[], appearance_filters=[],
                      appearance_fields=[], appearance_colors=[], appearance_fonts=[])
        complete = not limited and failure is None
        remaining = self.ed.limit
        for i, row in enumerate(rows):
            detail = details.get(i)
            length = sum(len(detail.get(k, ())) for k in ('parameters','filters','fields','native')) if detail else 0
            full = detail is not None and length <= remaining
            if detail is not None and length > remaining:
                limited = True
            revision = self.revision(rows, i, detail) if full and self.distinguishable(rows, details, i) else None
            result['conditional_appearance'].append(dict(index=i, **row.values, revision=revision,
                                                         detail_complete=detail.get('complete') and full if detail else None))
            if detail is None:
                continue
            complete = complete and full and detail.get('complete', False)
            for name in ('parameters', 'filters', 'fields'):
                data = [dict(rule_index=i, **v) for v in detail.get(name, [])]
                result['appearance_'+name].extend(data[:remaining])
                remaining = max(0, remaining-len(data))
            for kind, native in detail.get('native', {}).items():
                if remaining <= 0: break
                remaining -= 1
                if kind in COLOR:
                    result['appearance_colors'].append(dict(rule_index=i, parameter=kind, red=native[0], green=native[1], blue=native[2]))
                else:
                    result['appearance_fonts'].append(dict(rule_index=i, **native))
        if limited:
            result.update(code='list_settings_limit', error='The conditional appearance details exceed max_rows; request one rule_index.', truncated=True)
        if failure is not None:
            result.update(failure)
        result['complete'] = complete
        return result

    def available_fields(self, section, depth, root_path):
        parent, before = self.summary()
        frame = self.full(parent, add=True)
        try:
            _, available, _ = self.part_view(frame, 'filters' if section == 'conditional_filters' else 'fields')
            result = self.ed.catalogue(available, depth, root_path)
        except B.Failure as exc:
            self.cancel_temporary(frame, parent, before, exc)
            raise
        self.close_temporary(frame, parent, before)
        return result

    def close_temporary(self, frame, parent, before):
        self.close_rule(frame, parent)
        if raw_sequence(parent.read()) != raw_sequence(before):
            fail('list_settings_changed', 'The temporary rule changed the parent settings.')

    def cancel_temporary(self, frame, parent, before, exc):
        if (safe(self.c) and self.ui.child is frame and exc.code in (
                'list_settings_field_unavailable', 'ambiguous_settings_field',
                'appearance_parameter_unavailable', 'list_settings_limit')):
            self.close_temporary(frame, parent, before)

    def preflight(self, rules, updates, replace=False):
        if replace:
            parent, rows = self.summary()
            details = {}
        else:
            parent, rows, details = self.witnesses()
        self.prepared = (rows, details)
        if updates:
            for update in updates:
                i = update.index
                if (i not in details or not self.distinguishable(rows, details, i) or
                        self.revision(rows, i, details[i]) != update.if_match):
                    fail('list_settings_changed', 'The conditional rule revision is stale, missing or ambiguous.', index=i)
            self.ed.record_witness = dict(summary=raw_sequence(rows), rules=[
                dict(index=u.index, detail=details[u.index]) for u in updates])
        entries = list(rules or []) + list(updates or [])
        if not entries:
            return
        frame = self.full(parent, add=True)
        try:
            for part in ('filters', 'fields'):
                _, available, _ = self.part_view(frame, part)
                for entry in entries:
                    self.ed.preflight(available, getattr(entry, part) or [])
            view, _, _ = self.part_view(frame, 'parameters')
            titles = [r.values['title'] for r in view.read()]
            for entry in entries:
                if entry.parameters:
                    for k in entry.parameters.model_fields_set:
                        if sum(t in PARAMETERS[k] for t in titles) != 1:
                            fail('appearance_parameter_unavailable', f'The native parameter {k} is unavailable.')
        except B.Failure as exc:
            self.cancel_temporary(frame, parent, rows, exc)
            raise
        self.close_temporary(frame, parent, rows)

    @staticmethod
    def preserves_parts(original, detail, changes):
        for part in ('filters', 'fields', 'parameters'):
            if part not in changes and any(original.get(k) != detail.get(k) for k in (part, 'raw_'+part)):
                return False
        changed = changes['parameters'].model_fields_set if 'parameters' in changes else set()
        # Parameter rows have the same order, with exact native names and
        # every extra column preserved. Check the original native values of
        # parameters not named by the patch too.
        for d in (original, detail):
            if len(d.get('parameters', [])) != len(d.get('raw_parameters', [])):
                return False
        def untouched(d):
            return [raw for p, raw in zip(d['parameters'], d['raw_parameters']) if p['parameter'] not in changed]
        return (untouched(original) == untouched(detail) and
                {k:v for k,v in original['native'].items() if k not in changed} ==
                {k:v for k,v in detail['native'].items() if k not in changed})

    def write(self, rules, updates, replace, baseline):
        parent, rows = self.summary()
        if self.prepared is None or raw_sequence(rows) != raw_sequence(self.prepared[0]) or raw_sequence(rows) != baseline:
            fail('list_settings_changed', 'The conditional appearance changed after preflight.')
        expected_details = dict(self.prepared[1])
        if replace:
            self.ed.delete_flat(parent, 'conditional_appearance')
            rows = []
            expected_details.clear()
        for i, rule in enumerate(rules or []):
            self.ui.stage = 'create_appearance'
            frame = self.ui.mutate(lambda: self.full(parent, add=True))
            expected = {}
            for part in ('parameters', 'filters', 'fields'):
                written = self.write_part(frame, part, getattr(rule, part),rule_index=len(rows))
                observed = self.read_part(frame, part,rule_index=len(rows))
                self.verify_part(written, observed)
                expected.update(observed)
                if not observed.get('complete', True) or not observed.get('filter_complete', True):
                    fail('appearance_value_unconfirmed', 'The new rule could not be completely verified.')
            self.close_rule(frame, parent, apply=True)
            index, new, prefix = self.ed.actual_ordinal(parent)
            after = parent.read()
            if (len(after) != len(rows)+1 or index != len(rows) or after[index] != new or
                    P.multiset(raw_sequence(after[:index+1])) != prefix or raw_sequence(after[:index]) != raw_sequence(rows)):
                fail('list_settings_add_failed', 'The conditional rule was not appended as expected.')
            parent.position(after, index)
            self.ed.enabled(parent, rule.enabled)
            rows = parent.read()
            if (len(rows) != len(after) or raw_sequence(rows[:index]) != raw_sequence(after[:index]) or
                    B.checkbox_state(rows[index].values['enabled']) is not rule.enabled or
                    self.details(parent, rows, index) != expected):
                fail('appearance_value_unconfirmed', 'The saved rule disagrees with the accepted rule editor.')
            expected_details[index] = expected
            self.ed.completed.append(dict(section='conditional_appearance', index=i, row=rows[index].values))
        for update in updates or []:
            self.ui.stage = 'update_appearance'
            i = update.index
            original = self.prepared[1][i]
            if rows[i].raw != self.prepared[0][i].raw or self.details(parent, rows, i) != original:
                fail('list_settings_changed', 'The conditional rule changed before its update.', index=i)
            # A previous update in this very call may have made another
            # summary identical to this one. The original if_match alone
            # cannot authorize the second update after that change.
            for j, other in enumerate(rows):
                if j == i or other.raw != rows[i].raw:
                    continue
                current = self.details(parent, rows, j)
                if (not current.get('complete') or current == original or
                        current != expected_details.get(j)):
                    fail('list_settings_changed', 'The conditional rule became ambiguous before its update.', index=i)
            changes = {k: getattr(update, k) for k in ('parameters', 'filters', 'fields') if k in update.model_fields_set}
            detail = self.details(parent, rows, i, changes=changes, baseline=original) if changes else original
            after = parent.read()
            if len(rows) != len(after) or raw_sequence(after[:i]+after[i+1:]) != raw_sequence(rows[:i]+rows[i+1:]):
                fail('list_settings_changed', 'Updating the rule changed another row.')
            if 'enabled' in update.model_fields_set:
                parent.position(after, i)
                self.ed.enabled(parent, update.enabled)
                after = parent.read()
            stable = {'presentation', 'scope'}
            if 'enabled' not in update.model_fields_set:
                stable.add('enabled')
            if (len(rows) != len(after) or raw_sequence(after[:i]+after[i+1:]) != raw_sequence(rows[:i]+rows[i+1:]) or
                    any(after[i].values[k] != rows[i].values[k] for k in stable) or
                    'enabled' in update.model_fields_set and B.checkbox_state(after[i].values['enabled']) is not update.enabled or
                    not self.preserves_parts(original, detail, changes)):
                fail('list_settings_changed', 'An unrequested rule part changed.')
            if not detail.get('complete', False):
                fail('appearance_value_unconfirmed', 'The updated rule could not be completely verified.')
            rows = after
            if self.details(parent, rows, i) != detail:
                fail('appearance_value_unconfirmed', 'The accepted rule update did not survive reopening.')
            expected_details[i] = detail
            self.ed.completed.append(dict(section='conditional_appearance', index=i, row=rows[i].values))
        self.ed.expected_rule_details = expected_details
        return raw_sequence(rows)
