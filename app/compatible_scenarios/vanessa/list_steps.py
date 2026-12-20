"""Vanessa filter steps using one standard list settings form."""
import _field_batches as B
import _list_settings as L
from _list_settings_advanced import Editor
from _list_ui import Frame, budget

from ..errors import Failure
from . import ui_steps as ui, values


_COMPARISON = {label.casefold(): key for key, labels in L.COMPARISONS.items() for label in labels}
_COMPARISON.update((key, key) for key in L.COMPARISONS)


def _filters(run, step):
    if not step.table:
        raise Failure('invalid_step_arguments', 'The step needs a table of filter conditions.')
    entries = []
    for row in run.table(step):
        if not 3 <= len(row) <= 4:
            raise Failure('invalid_step_arguments', 'A filter row needs a path, comparison, value and optional date.')
        field, operation, value, *date = (values.text(cell) for cell in row)
        comparison = _COMPARISON.get(operation.strip().casefold())
        if comparison is None:
            raise Failure('invalid_step_arguments', 'The list filter comparison is not recognized.', comparison=operation)
        options = dict(field_path=field, comparison=comparison, value=value)
        if date and date[0]:
            options['date'] = ui._date(date[0]).isoformat()
        entries.append(L.Filter.model_validate(options))
    return entries


def _list_target(run):
    buttons = ui.candidates(run, None, cls='Button')
    tables = ui.candidates(run, None, cls='Table')
    suffixes = ('НастроитьСписок', 'НастройкаСписка', 'ListSettings')
    names = {button.get('name') for button in buttons}
    matching = [table for table in tables if table.get('name')
                and any(table['name'] + suffix in names for suffix in suffixes)]
    if not matching and names.intersection(('ФормаНастройкаСписка', 'FormListSettings')):
        matching = tables
    return ui._one(matching, 'The form does not identify a unique list with standard settings.')


def _attach(run, ed):
    active = ed.ui.active()
    roots = ed.ui.windows()
    forms = [obj for obj in B.strict_children(run.R, ed.c, active) if obj.get('form_name') == 'DynamicListSettings']
    form = ui._one(forms, 'Open the standard list settings to update its filter rows.')
    ed.frame = ed.ui.frame = Frame(ed.ui, roots[active], form, [])
    ed.frame.refresh()
    B.ensure_pending(run.R, ed.c, None)
    B.ensure_area_pending(run.R, ed.c, form['key'])
    import _selection_proof as P
    P.ensure_clean_form(run.R, ed.c, form)


def filters(run, entry, args, step, *, existing=False, optional=False, clear=False):
    specifications = [] if clear else _filters(run, step)
    address = ui.address(_list_target(run)) if not existing else dict(key=None, handle=None)
    target = run.sessions.target()
    with run.sessions.context(target), budget(run.R, target.client, min(180, run.left())):
        ed = Editor(run.R, target.client, limit=500, **address)
        try:
            if existing:
                _attach(run, ed)
            else:
                ed.open('set_list_settings')
            verified = []
            if specifications:
                view, _ = ed.field_view('filters')
                for spec in specifications:
                    try:
                        ed.preflight(view, [spec])
                    except B.Failure as exc:
                        if not optional or exc.code not in ('list_settings_field_unavailable', 'field_path_not_found'):
                            raise
                    else:
                        verified.append(spec)
            if not existing:
                ed.frame.refresh()
                before = ed.ui.windows()
                reset = ed.frame.one('ФормаСтандартныеНастройки', 'Button')
                ed.ui.mutate(lambda: ed.frame.call('click', reset))
                if ed.ui.active() != ed.frame.window['key'] or ed.ui.windows().keys() != before.keys():
                    raise Failure('list_settings_confirmation_required', 'The standard reset requires confirmation.')
            if verified:
                baseline = ed.read_section('filters', hierarchy_rows=True, raw=True)
                ed.write_section('filters', verified, False, baseline)
                if ed.date_checks.get(None):
                    view, _ = ed.section('filters')
                    ed.verify_saved_dates(view)
            if not existing:
                ed.close(True)
        except B.Failure as exc:
            raise Failure(exc.code, str(exc), stage=ed.ui.stage, **exc.details) from exc
    return True
