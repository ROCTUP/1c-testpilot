"""Run the native Output List dialog without reading or selecting source rows."""
from collections import Counter
from typing import Annotated
from pydantic import StrictStr, Field
import time

import _document_exports as D
import _field_batches as B
import _list_ui as U
import _selection_proof as P
import tc1c


Columns = Annotated[list[Annotated[StrictStr, Field(min_length=1)]], Field(min_length=1, max_length=10000)]
REQUIRED = (('DocumentTypeElement', 'EditField'), ('AvailableColumnsElement', 'Table'),
            ('Check', 'EditField'), ('Presentation', 'EditField'), ('Ok', 'Button'))
SHEET_TYPES = ('Табличный документ', 'Spreadsheet document')


def validate(options):
    columns = options.get('columns')
    if columns is not None and (not isinstance(columns, list) or not 1 <= len(columns) <= 10000
                                or any(not isinstance(x, str) or not x for x in columns)
                                or len(set(columns)) != len(columns)):
        U.fail('invalid_columns', 'columns must be a list of 1–10000 distinct nonempty displayed column titles.')
    if any(type(options.get(name, False)) is not bool for name in ('only_selected', 'with_children')):
        U.fail('invalid_output_options', 'only_selected and with_children must be booleans.')
    error = D.timeout_error(options.get('timeout', 180))
    if error:
        U.fail(error['code'], error['error'])


def boolean(text):
    if text in ('Да', 'Yes'):
        return True
    if text in ('Нет', 'No'):
        return False
    U.fail('list_output_option_unavailable', 'A standard checkbox value could not be read.')


class Output:
    def __init__(self, S, c, key, handle):
        self.ui = U.UI(S, c, key, handle)
        self.S, self.c = S, c
        self.dialog = None
        self.document = None
        self.confirmed = False
        self.source_selection = None
        self.out = dict(ok=False, target=key, dialog_open=False, document_open=False)

    def guard(self):
        frame, ui = self.dialog, self.ui
        frame.refresh()
        roots = ui.windows()
        source = ui.source
        if not U.same(roots.get(source.window['key']), source.window):
            U.fail('window_changed', 'The source list window changed.')
        if not any(U.same(x, source.form) for x in B.strict_children(self.S, self.c, source.window['key'])):
            U.fail('window_changed', 'The source list form changed.')
        ui.live(ui.target)

    def text(self, obj):
        return self.dialog.call('get_text', obj).get('text')

    def sheet_type(self):
        self.guard()
        field = self.dialog.one('DocumentTypeElement', 'EditField')
        if self.text(field) not in SHEET_TYPES:
            self.dialog.call('open_drop_list', field)
            choices = P.collection(self.S, self.c, field, choices=True, exact_receiver=True)
            matches = [i for i, row in enumerate(choices) if row['text'] in SHEET_TYPES]
            if len(matches) != 1:
                U.fail('list_output_option_unavailable', 'The spreadsheet-document choice is unavailable.')
            if P.collection(self.S, self.c, field, choices=True, exact_receiver=True) != choices:
                U.fail('list_output_option_unavailable', 'The document choices changed.')
            self.dialog.call('choose_from_drop_list', field, value=matches[0])
        self.guard()
        if self.text(field) not in SHEET_TYPES:
            U.fail('list_output_option_unavailable', 'The spreadsheet-document choice was not confirmed.')

    def flag(self, name, desired):
        self.guard()
        field = self.dialog.one(name, 'EditField')
        if field.get('type') != 'CheckBoxField':
            U.fail('list_output_option_unavailable', 'The standard checkbox is not available: ' + name)
        current = self.flag_value(name, field)
        if desired and name == 'WithChildrenElement' and self.out.get('with_children_applicable') is False:
            U.fail('list_output_option_unavailable', 'Subordinate-row output is not available for this list.')
        if current != desired:
            self.ui.mutate(lambda: self.dialog.call('set_check', field))
        self.guard()
        if self.flag_value(name, field) != desired:
            U.fail('list_output_option_unavailable', 'The requested checkbox value was not confirmed: ' + name)

    def flag_value(self, name, field):
        self.dialog.guard()
        value = self.S.tc_get_text(**P.address(field))
        if value.get('ok'):
            return boolean(value.get('text'))
        # The exact native output form hides this option for flat lists.
        # Status 17 alone is not proof: require the hidden control as well.
        if (name == 'WithChildrenElement' and value.get('status_code') == 17
                and self.S._cell_flag(self.c, self.S.G.CURRENT_VISIBLE, **P.address(field)) is False):
            self.out['with_children_applicable'] = False
            return False
        B.require_result(value)
        U.fail('list_output_option_unavailable', 'The checkbox value could not be established: ' + name)

    def columns(self, wanted=None, baseline=None):
        self.guard()
        S, c, frame = self.S, self.c, self.dialog
        table = frame.one('AvailableColumnsElement', 'Table')
        name, mark = frame.one('Presentation', 'EditField'), frame.one('Check', 'EditField')
        if name.get('type') != 'LabelField' or mark.get('type') != 'CheckBoxField' or any(
                S._table_owner(x['key']) != table['key'] for x in (name, mark)):
            U.fail('list_output_columns_unavailable', 'The standard columns table could not be identified.')
        class ColumnScan(P.Scan):
            def rows(self):
                self.guard()
                return [{k:P.plain(v) for k,v in row.items()}
                        for row in P.collection(self.S,self.c,self.table,exact_receiver=True)]
        scan = ColumnScan(S, c, table, frame.window['key'], 10000)
        selected = scan.select_first()
        result = []
        while selected:
            self.guard()
            if len(result) >= 10000 or len(selected) != 1:
                U.fail('list_output_columns_unavailable', 'The complete column catalogue could not be established.')
            row = selected[0]
            caption = row.get(name.get('title'))
            checked = boolean(row.get(mark.get('title')))
            if not isinstance(caption, str) or not caption:
                U.fail('list_output_columns_unavailable', 'A column caption could not be read.')
            item = dict(title=caption, selected=checked)
            if baseline is not None and (len(result) >= len(baseline) or item != baseline[len(result)]):
                U.fail('list_output_columns_changed', 'The columns or marks changed during preparation.')
            if wanted is not None:
                desired = caption in wanted
                if desired != checked:
                    before = P.current_cell(S, c, table, name['name'], exact_receiver=True)
                    if before != caption:
                        U.fail('list_output_columns_changed', 'The current catalogue row changed.')
                    frame.activate(mark)
                    if (P.current_cell(S, c, table, name['name'], exact_receiver=True) != caption
                            or boolean(P.current_cell(S, c, table, mark['name'], exact_receiver=True)) != checked):
                        U.fail('list_output_columns_changed', 'The current catalogue row changed during activation.')
                    self.ui.mutate(lambda: frame.call('set_check', mark))
                    if scan.rows() != [{**row, mark['title']: 'Да' if desired and row[mark['title']] in ('Да','Нет')
                                      else 'Нет' if not desired and row[mark['title']] in ('Да','Нет')
                                      else 'Yes' if desired else 'No'}]:
                        U.fail('list_output_columns_changed', 'The changed column mark could not be confirmed.')
                    checked = desired
            result.append(dict(title=caption, selected=checked))
            scan.clear()
            scan.move('goto_next_row')
            selected = scan.rows()
        if baseline is not None and len(result) != len(baseline):
            U.fail('list_output_columns_changed', 'The catalogue length changed.')
        if not result:
            U.fail('list_output_columns_unavailable', 'No output columns are available.')
        return result

    def find_document(self, before):
        S, c, ui = self.S, self.c, self.ui
        while True:
            U.check(c)
            roots = ui.windows()
            added = set(roots) - set(before)
            active = S._window(c)
            wk = active.get('key') if active.get('ok') else None
            if (len(added) == 1 and wk in added and self.dialog.window['key'] not in roots):
                forms = [o for o in B.strict_children(S, c, wk) if o.get('class') == 'ManagedForm']
                if len(forms) != 1 or forms[0].get('form_name') != 'SpreadsheetDocumentForm':
                    U.fail('list_output_document_unavailable', 'An unexpected window opened instead of the document.')
                fields = [o for o in ui.objects(forms[0]['key']) if o.get('name') == 'SpreadsheetDocument'
                          and o.get('type') == 'SpreadsheetDocumentField' and o.get('handle')]
                if len(fields) != 1:
                    U.fail('list_output_document_unavailable', 'The output document field is missing or ambiguous.')
                self.document = fields[0]
                self.out.update(ok=True, document=self.document, window=roots[wk], document_open=True,
                                dialog_open=False, dimensions=None)
                try:
                    h, w = S._document_bounds(c, **P.address(self.document))
                    self.out['dimensions'] = dict(rows=h, columns=w)
                except Exception:
                    self.out['dimensions_reason'] = 'The output opened, but its dimensions could not be read.'
                return
            if len(added) > 1 or (wk in added and self.dialog.window['key'] in roots):
                U.fail('window_changed', 'Unexpected windows opened during output. Inspect the active window.')
            time.sleep(min(.05, max(0., c._io_deadline-time.monotonic())))

    def run(self, columns, only_selected, with_children):
        ui, S, c = self.ui, self.S, self.c
        try:
            ui.source_frame(activate=False, read_only=True)
            command = ui.command('output')
            ui.source_guard()
            if only_selected:
                self.source_selection = P.collection(S,c,ui.target,exact_receiver=True)
                if not self.source_selection:
                    U.fail('no_selection', 'Select the desired source rows before using only_selected.')
            ui.stage = 'open_dialog'
            self.out['dialog_open'] = None
            self.dialog = ui.open_dialog(ui.source, lambda: ui.mutate(lambda: ui.call('click', command)),
                                         ('UniversalListOutput',), REQUIRED, wait=max(.01, c._io_deadline-time.monotonic()))
            self.out['dialog_open'] = True
            ui.stage = 'read_columns'
            self.sheet_type()
            baseline = self.columns()
            if columns is not None:
                counts = Counter(r['title'] for r in baseline)
                if any(counts[name] != 1 for name in columns):
                    U.fail('list_output_columns_unavailable', 'Requested column titles are missing or ambiguous.',
                           available_columns=baseline)
            ui.stage = 'set_options'
            self.flag('OnlySelectedElement', only_selected)
            self.flag('WithChildrenElement', with_children)
            expected = baseline if columns is None else self.columns(set(columns), baseline)
            final = self.columns()
            if final != expected:
                U.fail('list_output_columns_changed', 'The final column marks differ from the requested selection.')
            self.out.update(columns=[r['title'] for r in final if r['selected']],
                            only_selected=only_selected, with_children=with_children)
            if not self.out['columns']:
                U.fail('list_output_columns_unavailable', 'At least one output column must be selected.', available_columns=final)
            self.guard()
            if self.text(self.dialog.one('DocumentTypeElement')) not in SHEET_TYPES or any(
                    self.flag_value(name, self.dialog.one(name)) != value for name, value in (
                        ('OnlySelectedElement', only_selected), ('WithChildrenElement', with_children))):
                U.fail('list_output_option_unavailable', 'A final output option changed.')
            if only_selected:
                # The standard modal editor may make its source collection
                # unreadable. A passive positive read can detect a change,
                # but equal displayed rows are not a stable row identity.
                try:
                    current=P.collection(S,c,ui.target,exact_receiver=True)
                except tc1c.OperationError as exc:
                    if exc.status not in (7,9,10,17):
                        raise
                else:
                    if P.multiset(current)!=P.multiset(self.source_selection):
                        U.fail('selection_changed', 'The source selection changed while preparing output. No confirmation was sent.')
                self.guard()
            before = ui.windows()
            ui.stage = 'confirm'
            self.out['document_open'] = None
            ui.mutate(lambda: self.dialog.call('click', self.dialog.one('Ok', 'Button')))
            self.confirmed = True
            ui.stage = 'find_document'
            self.find_document(before)
        except Exception as exc:
            self.out.update(U.error(c, exc, 'list_output_timeout'), ok=False)
            if ui.stage == 'open_dialog' and self.out.get('code') == 'list_settings_unavailable':
                self.out['code'] = 'list_output_dialog_unavailable'
            if U.safe(c):
                try:
                    roots = ui.windows()
                    if self.dialog:
                        self.out['dialog_open'] = U.same(roots.get(self.dialog.window['key']), self.dialog.window)
                        if self.out['dialog_open']:
                            self.out['dialog'] = self.dialog.window
                except Exception:
                    pass
        self.out.update(stage='done' if self.out['ok'] else ui.stage, changes_started=ui.changes_started)
        return self.out


def run(S, c, key, handle, action, *, columns=None, only_selected=False, with_children=False, timeout=180):
    return Output(S, c, key, handle).run(columns, only_selected, with_children)
