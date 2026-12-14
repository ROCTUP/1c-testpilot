"""Recognize the generated controls of standard report user settings.

Only descriptors from the same managed form are used. In particular the
number of a BSP replacement period is not the index of the user setting.
"""
import re


PREFIX = 'КомпоновщикНастроекПользовательскиеНастройки'
ROLE = re.compile(re.escape(PREFIX) + r'Элемент(\d+)(Использование|Значение|ВидСравнения)\Z')
GROUP = re.compile(re.escape(PREFIX) + r'(?:Строка\d+(?:Колонка\d+)?|Колонка\d+|Элемент\d+)?(?:Использование|Значение|ВидСравнения)?\Z')
SIMPLE_GROUP = re.compile(r'(?:НастройкиПростогоРежима|(?:Основное|Дополнительно)(?:(?:Строка|Колонка|Элемент)\d+)*(?:Использование|Значение|ВидСравнения)?)\Z')
ROLES = {'Использование': 'use', 'Значение': 'value', 'ВидСравнения': 'comparison'}
PERIOD_GROUP = re.compile(r'Период(\d+)\Z')
REPORT_FORMS = {'ОбщаяФорма.ФормаОтчета', 'CommonForm.ReportForm'}
SETTINGS_FORMS = {'ОбщаяФорма.ФормаНастроекОтчета', 'CommonForm.ReportSettingsForm'}


def named_report(form):
    name = (form or {}).get('form_name') or ''
    return bool(form and form.get('class') == 'ManagedForm' and
                (name.startswith(('Отчет.', 'Report.')) or name in REPORT_FORMS))


def named_editor(form):
    name = (form or {}).get('form_name') or ''
    return bool(form and form.get('class') == 'ManagedForm' and
                (name in SETTINGS_FORMS or name.startswith(('Отчет.', 'Report.')) and
                 name.endswith(('.ФормаНастроек', '.SettingsForm'))))


def role(obj):
    m = ROLE.fullmatch(obj.get('name') or '')
    if not m or obj.get('class') != 'EditField':
        return None
    kind = obj.get('type')
    if m[2] == 'Использование' and kind != 'CheckBoxField':
        return None
    if m[2] != 'Использование' and kind not in ('InputField', 'PeriodField', 'CheckBoxField'):
        return None
    return m[1], ROLES[m[2]]


def owned(form,obj):
    key=obj.get('key','');prefix=form['key']+'.'
    return key.startswith(prefix) and not re.search(r'\.(?:Table|ManagedForm|UnmanagedForm)\[',key[len(form['key']):])


def root_for(obj, nodes, form):
    key = obj.get('key', '')
    if not form or not key.startswith(form['key'] + '.'):
        return None
    roots = [n for n in nodes.values() if n.get('class') == 'Group' and
             n.get('type') == 'UsualGroup' and (n.get('name') == PREFIX or named_editor(form) and n.get('name')=='НастройкиПростогоРежима') and
             owned(form,n)]
    return roots[0] if len(roots) == 1 and key.startswith(roots[0]['key']+'.') else None


def _service_ancestor(obj, ancestor, form, nodes):
    """A generated layout group does not impose its own editable flag on a field.

    This is NOT a visibility exception, or an exception for a table column,
    arbitrary group, the target itself, or the surrounding managed form.
    """
    if not (named_report(form) or named_editor(form)):
        return False
    replacement=None
    if not role(obj):
        replacement=replacement_for(obj,nodes,form)
        if replacement is None:return False
    if (ancestor.get('class') != 'Group' or ancestor.get('type') != 'UsualGroup' or
            not obj['key'].startswith(ancestor['key'] + '.')):
        return False
    if replacement:
        value,group,parts=replacement
        if ancestor['key']==group['key'] or ancestor['key'].startswith(group['key']+'.') and ancestor.get('name')=='ГруппаВыбрать'+group['name']:
            return True
        return _service_ancestor(value,ancestor,form,nodes)
    root = root_for(obj, nodes, form)
    if root is None or not (ancestor['key'] == root['key'] or ancestor['key'].startswith(root['key']+'.')):
        return False
    # Require the actual lineage under the generated container, not merely a
    # suffix of a name in an unrelated group or a similarly named column.
    pattern=SIMPLE_GROUP if root['name']=='НастройкиПростогоРежима' else GROUP
    if not pattern.fullmatch(ancestor.get('name') or ''):return False
    tail = obj['key'][len(root['key']):]
    if '.Table[' in tail or '.ManagedForm[' in tail:
        return False
    parent = obj['key'].rsplit('.', 1)[0]
    while parent != root['key']:
        node = nodes.get(parent)
        if not node or node.get('class') != 'Group' or node.get('type') != 'UsualGroup' or not pattern.fullmatch(node.get('name') or ''):
            return False
        parent = parent.rsplit('.', 1)[0]
    return True


def caption(obj):
    title = obj.get('title') or ''
    return title[:-1].rstrip() if title.endswith(':') else title


def _periods(nodes, root):
    for group in nodes.values():
        match = PERIOD_GROUP.fullmatch(group.get('name') or '')
        if (not match or group.get('class') != 'Group' or group.get('type') != 'UsualGroup' or
                not group['key'].startswith(root['key']+'.')):
            continue
        index = match[1]
        wanted = {'period_start': ('Период'+index+'ДатаНачала', 'EditField'),
                  'period_end': ('Период'+index+'ДатаОкончания', 'EditField'),
                  'period_button': ('ВыбратьПериод'+index, 'Button')}
        parts = {}
        for name, (technical, cls) in wanted.items():
            found = [o for o in nodes.values() if o.get('name') == technical and o.get('class') == cls and
                     o['key'].startswith(group['key']+'.') and o.get('handle')]
            if len(found) != 1:
                break
            parts[name] = found[0]
        if len(parts) == len(wanted):
            yield group, parts


def replacement_for(obj,nodes,form):
    """Return the generated placeholder and the exact BSP period controls."""
    if not re.fullmatch(r'(?:Период\d+Дата(?:Начала|Окончания)|ВыбратьПериод\d+)',obj.get('name') or ''):
        return None
    root=root_for(obj,nodes,form)
    if root is None:return None
    matches=[]
    for group,parts in _periods(nodes,root):
        if obj['key'] not in {o['key'] for o in parts.values()}:continue
        for value in nodes.values():
            r=role(value)
            if not r or r[1]!='value':continue
            name=caption(value)
            if (group['key'].startswith(value['key'].rsplit('.',1)[0]+'.') and
                    caption(parts['period_start']) in (name,name+' (дата начала)') and
                    caption(parts['period_end'])==name+' (дата окончания)' and
                    _service_ancestor(value,root,form,nodes)):
                matches.append((value,group,parts))
    return matches[0] if len(matches)==1 else None


def inventory(form, objects, *, editor=False):
    """Return logical settings or raise for an unrecognized/ambiguous layout."""
    nodes = {o['key']: o for o in objects}
    nodes[form['key']] = form
    if not (named_editor(form) if editor else named_report(form)):
        raise ValueError('The addressed form is not a recognized standard report form.')
    if not editor and not any(o.get('type') == 'SpreadsheetDocumentField' and owned(form,o) for o in nodes.values()):
        raise ValueError('The report result field could not be established.')
    roots = [o for o in nodes.values() if o.get('class') == 'Group' and o.get('type') == 'UsualGroup' and
             o.get('name') in ((PREFIX,'НастройкиПростогоРежима') if editor else (PREFIX,)) and owned(form,o)]
    if len(roots) != 1:
        raise ValueError('The standard report settings container is missing or ambiguous.')
    root = roots[0]
    groups = {}
    for o in nodes.values():
        if not o['key'].startswith(root['key']+'.') or not ROLE.fullmatch(o.get('name') or ''):
            continue
        # BSP uses non-editable labels for absent use/value slots, including
        # the label of a checkbox-only setting. They are not controls.
        if o.get('class') == 'Decoration' and o.get('type') == 'Label':
            continue
        entry = role(o)
        if entry is None or not o.get('handle') or not _service_ancestor(o, root, form, nodes):
            raise ValueError('An unrecognized generated report setting control was found.')
        index, name = entry
        roles = groups.setdefault(index, {})
        if name in roles:
            raise ValueError('Several controls represent one generated setting role.')
        roles[name] = o
    periods = list(_periods(nodes, root))
    used = set()
    result = []
    for index, controls in groups.items():
        rep = controls.get('use') or controls.get('value')
        if rep is None:
            raise ValueError('The generated setting has no use or value control.')
        value = controls.get('value')
        name = caption(value or rep)
        kind = 'field' if value else 'flag'
        if value:
            parent = value['key'].rsplit('.', 1)[0]
            candidates = [(g, parts) for g, parts in periods if g['key'].startswith(parent+'.') and
                          caption(parts['period_start']) in (name, name+' (дата начала)') and
                          caption(parts['period_end']) == name+' (дата окончания)']
            if len(candidates) > 1:
                raise ValueError('Several replacement periods match one setting.')
            if candidates:
                group, parts = candidates[0]
                if group['key'] in used:
                    raise ValueError('One replacement period matches several settings.')
                used.add(group['key'])
                controls.update(parts)
                kind = 'period'
            elif value.get('type') == 'PeriodField':
                kind = 'period'
        result.append(dict(index=index, name=name, kind=kind, controls=controls, representative=rep))
    if any(g['key'] not in used for g, _ in periods):
        raise ValueError('A replacement period could not be attributed to its generated setting.')
    return result


def service_ancestor(obj,ancestor,form,nodes):
    """Accept only a control from the complete recognized report inventory."""
    if not _service_ancestor(obj,ancestor,form,nodes):return False
    # Report-specific settings forms also start with "Отчет."; classify
    # those by their actual standard simple/advanced editor structure.
    editor=named_editor(form)
    if editor and not all(any(o.get('name')==name for o in nodes.values()) for name in
                          ('РасширенныйРежим','СтраницаОтборы','Отборы')):
        return False
    try:settings=inventory(form,nodes.values(),editor=editor)
    except (ValueError,KeyError,TypeError):return False
    return any(any(o['key']==obj['key'] and o.get('handle')==obj.get('handle') for o in s['controls'].values()) for s in settings)
