"""Command-interface discovery and bounded, connection-owned menu catalogues."""
from collections import OrderedDict
from copy import deepcopy
import json
import math
import time

import guids as G

MAX_WINDOWS = 20
MAX_ELEMENTS = 10000
MAX_BYTES = 4 * 1024 * 1024
# A quiet interval reduces startup races; it cannot rule out a later application event.
STABLE_SECONDS = 2.0
POLL_INTERVAL = 0.5


class Failure(RuntimeError):
    def __init__(self, code, message, **details):
        super().__init__(message)
        self.code = code
        self.details = details


def _pause(client):
    remaining = client._io_deadline - time.monotonic()
    if remaining <= 0:
        raise Failure('command_interface_not_ready',
                      'Windows and the command interface did not settle before the deadline. Retry when startup finishes.')
    time.sleep(min(POLL_INTERVAL, remaining))


def _window_description(row):
    return dict(key=row[0], title=row[1], url=row[2])


def _window_changes(before, after):
    old, new = ({row[0]: row for row in state[1]} for state in (before, after))
    changes = {}
    for name, source, other in (('opened', new, old), ('closed', old, new)):
        rows = [_window_description(row) for key, row in source.items() if key not in other]
        if rows:
            changes[name] = rows
    updated = [dict(before=_window_description(old[key]), after=_window_description(row))
               for key, row in new.items() if key in old and old[key] != row]
    if updated:
        changes['updated'] = updated
    if before[0] != after[0]:
        changes['active_window'] = dict(before=before[0], after=after[0])
    return changes


def is_cached(client, key=None, all_sections=False, refresh=False):
    if client is None or all_sections is not True or refresh:
        return False
    key = key or vars(client).get('_command_main_window')
    return key in vars(client).get('_command_catalogues', {})


def validate(all_sections, section, search, limit, offset, refresh, timeout):
    if type(all_sections) is not bool or type(refresh) is not bool:
        raise Failure('invalid_argument', 'all_sections and refresh must be booleans.')
    if type(limit) is not int or not 1 <= limit <= 200 or type(offset) is not int or offset < 0:
        raise Failure('invalid_argument', 'limit must be 1..200; offset must be a nonnegative integer.')
    if any(v is not None and (not isinstance(v, str) or not v.strip()) for v in (section, search)):
        raise Failure('invalid_argument', 'section and search must be nonempty strings.')
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or not 0 < timeout <= 3600:
        raise Failure('invalid_argument', 'timeout must be greater than zero and at most 3600 seconds.')
    if not all_sections and (section is not None or search is not None or refresh or offset or limit != 50):
        raise Failure('invalid_argument', 'Use all_sections=true for catalogue filters, paging or refresh.')
    if all_sections and offset and section is None and search is None:
        raise Failure('invalid_argument', 'Choose section or search before paging commands.')


def _menu(items):
    return next((o for o in items if o.get('key', '').endswith('.CI.SWINFP')), None)


def _sections(items):
    return [o for o in items if o.get('class') == 'CIButton'
            and o.get('key', '').rpartition('.')[0].endswith('.CI.SubSystems')]


def _section_id(section):
    # Built-in sections can expose commands without having a navigation URL themselves.
    return section.get('url') or 'section:' + section['key'].rsplit('CIButton[', 1)[1].rstrip(']')


def _selected(items, sections):
    if not _menu(items):
        return None
    matches = [s for s in sections if any(
        s['key'].rsplit('CIButton[', 1)[1].rstrip(']') + ':' in o['key']
        for o in items if '.CI.SWINFP.' in o.get('key', ''))]
    if len(matches) != 1:
        raise Failure('menu_state_unavailable', 'Cannot identify the open section; close its menu and retry.')
    return matches[0]


def _signature(items):
    return sorted((o['key'], o.get('title') or '', o.get('url') or '') for o in items)


def _commands(items, section):
    menu = _menu(items)
    if menu is None:
        return []
    descendants = [o for o in items if o['key'].startswith(menu['key'] + '.')]
    groups = [o for o in descendants if o.get('class') == 'CIGroup']
    result = []
    for obj in descendants:
        if obj.get('class') != 'CIButton':
            continue
        parents = sorted((g for g in groups if obj['key'].startswith(g['key'] + '.')), key=lambda g: len(g['key']))
        title = obj.get('title') or ''
        result.append(dict(title=title, path=[section.get('title') or ''] +
                           [g.get('title') or '' for g in parents] + [title],
                           url=obj.get('url') or None))
    return result


class Reader:
    def __init__(self, runtime, client, window):
        self.R, self.c, self.window = runtime, client, window

    def tree(self):
        r = self.c.send_cmd(G.GET_COMMAND_INTERFACE, self.window, kind='read', middle=self.R.RC)
        if not r.get('ok'):
            raise Failure('command_interface_unavailable', 'Could not read this window command interface.')
        roots = self.R._coll(r, self.window)
        items = list(roots)
        for root in roots:
            items.extend(self.R._search_objects(self.c, root['key']))
        if len(items) > MAX_ELEMENTS:
            raise Failure('command_interface_too_large', 'The command interface exceeds 10000 elements.')
        return items

    def windows(self):
        active = self.R._window(self.c)
        if not active.get('ok') or not active.get('key'):
            raise Failure('window_state_unavailable', 'Cannot verify the active window before menu navigation.')
        return active['key'], sorted((w['key'], w.get('title') or '', w.get('url') or '')
                                     for w in self.R._read_open_windows(self.c))

    def stable(self):
        previous, since = None, None
        while time.monotonic() < self.c._io_deadline:
            before = self.windows()
            items = self.tree()
            after = self.windows()
            state = after, _signature(items)
            now = time.monotonic()
            if before != after or state != previous:
                since = now
            elif now - since >= STABLE_SECONDS:
                return items, after
            previous = state
            _pause(self.c)
        raise Failure('command_interface_not_ready',
                      'Windows and the command interface did not settle before the deadline. Retry when startup finishes.')

    def check_windows(self, before, *, restoring=False):
        after = self.windows()
        if after == before:
            return
        changes = _window_changes(before, after)
        # Identify new forms only on failure, without adding reads to normal scanning.
        for window in changes.get('opened', []):
            if (getattr(self.c, '_pending', 0) or time.monotonic() >= self.c._io_deadline
                    or not hasattr(self.R, '_form_title')):
                break
            try:
                title, form = self.R._form_title(self.c, window['key'])
                if title and not window['title']:
                    window['title'] = title
                if form:
                    window['form_name'] = form
            except Exception:
                break  # Keep the observed change even if its optional description fails.
        raise Failure('window_changed' if restoring else 'section_changed_window',
                      'Window state changed; the original menu was not restored.' if restoring else
                      'Window state changed during the scan. Inspect window_changes; no form was closed.',
                      window_changes=changes)

    def click(self, section):
        try:
            for kind in ('action', 'commit'):
                r = self.c.send_cmd(G.CLICK_CI, section['key'], kind=kind, middle=b'', handle=section.get('handle'))
                if not r.get('ok'):
                    raise Failure('section_open_failed', 'The client refused to open the section.')
        finally:
            self.R._state['window_key'] = None

    def scan(self):
        initial, before = self.stable()
        sections = _sections(initial)
        selected = _selected(initial, sections)
        catalogue = dict(sections=[dict(section=_section_id(s), title=s.get('title') or '',
                                         command_count=None, read=False) for s in sections],
                         entries=[], complete=False, restored=False)
        current_section = None
        try:
            if not sections:
                raise Failure('sections_unavailable', 'No section buttons are available in this window.')
            for section, row in zip(sections, catalogue['sections']):
                current_section = section
                current = self.tree()
                opened = _selected(current, sections)
                self.check_windows(before)
                if opened is None or opened['key'] != section['key']:
                    self.click(section)
                self.check_windows(before)
                current = self.tree()
                self.check_windows(before)
                opened = _selected(current, sections)
                if opened is None or opened['key'] != section['key']:
                    raise Failure('section_menu_unavailable', 'The section did not expose its command menu.')
                commands = _commands(current, section)
                entries = catalogue['entries'] + [dict(command=cmd, section=_section_id(section)) for cmd in commands]
                if len(entries) > MAX_ELEMENTS or len(json.dumps(entries, ensure_ascii=True).encode()) > MAX_BYTES:
                    raise Failure('command_interface_too_large', 'The menu catalogue exceeds its storage limit.')
                catalogue['entries'] = entries
                row.update(command_count=len(commands), read=True)
            catalogue['complete'] = True
        except Exception as exc:
            catalogue['scan_error'] = dict(code=getattr(exc, 'code', 'section_scan_failed'), error=str(exc),
                                           section=_section_id(current_section) if current_section else None,
                                           **getattr(exc, 'details', {}))
        # Never send more commands after a timeout or after a section opened a form.
        try:
            changes = catalogue.get('scan_error', {}).get('window_changes')
            if changes:
                raise Failure('window_changed', 'Window state changed; the original menu was not restored.',
                              window_changes=changes)
            if getattr(self.c, '_pending', 0) or time.monotonic() >= self.c._io_deadline:
                raise Failure('restoration_unavailable', 'No safe time remains to restore the menu.')
            self.check_windows(before, restoring=True)
            current = self.tree()
            opened = _selected(current, sections)
            if selected is None and opened is not None:
                self.click(opened)
            elif selected is not None and (opened is None or selected['key'] != opened['key']):
                self.click(selected)
            self.check_windows(before, restoring=True)
            restored = _signature(self.tree()) == _signature(initial)
            self.check_windows(before, restoring=True)
            catalogue['restored'] = restored
            if not catalogue['restored']:
                raise Failure('restoration_unverified', 'The original window and command menu state could not be verified.')
        except Exception as exc:
            catalogue['restoration_error'] = dict(code=getattr(exc, 'code', 'restoration_failed'), error=str(exc),
                                                  **getattr(exc, 'details', {}))
        return catalogue


def page(catalogue, section, search, limit, offset):
    result = {k: deepcopy(v) for k, v in catalogue.items() if k != 'entries'}
    result.update(ok=True, total_commands=len(catalogue['entries']))
    if not catalogue['complete']:
        result.update(refresh_required=True,
                      message='The saved catalogue is incomplete. Inspect scan_error and the window state, then call '
                              'get_command_interface with all_sections=true, refresh=true. Search and paging do not retry the scan.')
        if not any(s['read'] for s in catalogue['sections']):
            result.update(ok=False, code='command_catalogue_incomplete',
                          error='No section was read. See scan_error for the reason; this is not an empty catalogue.')
    if section is None and search is None:
        return result
    entries = catalogue['entries']
    if section is not None:
        matches = [s for s in catalogue['sections'] if s['section'] == section or s['title'] == section]
        if len(matches) != 1:
            raise Failure('section_not_found' if not matches else 'ambiguous_section',
                          'Use the section identifier returned in sections.')
        entries = [e for e in entries if e['section'] == matches[0]['section']]
        result['section_read'] = matches[0]['read']
    if search is not None:
        entries = [e for e in entries if search.casefold() in ' / '.join(e['command']['path']).casefold()]
    commands = [deepcopy(e['command']) for e in entries[offset:offset + limit]]
    end = offset + len(commands)
    result.pop('sections', None)
    result.update(commands=commands, total=len(entries), offset=offset, returned=len(commands),
                  has_more=end < len(entries), next_offset=end if end < len(entries) else None)
    return result


def get(R, c, key, all_sections, section, search, limit, offset, refresh, timeout):
    try:
        validate(all_sections, section, search, limit, offset, refresh, timeout)
        cache = vars(c).setdefault('_command_catalogues', OrderedDict())
        saved_key = key or vars(c).get('_command_main_window')
        if all_sections and not refresh and saved_key in cache:
            cache.move_to_end(saved_key)
            return dict(page(cache[saved_key], section, search, limit, offset), cached=True)
        if all_sections and not refresh and (section is not None or search is not None):
            raise Failure('command_catalogue_unavailable',
                          'First call with all_sections=true and no filters to collect sections, or request refresh=true.')
        old_deadline = getattr(c, '_io_deadline', None)
        c._io_deadline = min(old_deadline or float('inf'), time.monotonic() + timeout)
        try:
            if key is not None:
                window = R._winkey(c, key)
            else:
                while True:
                    try:
                        windows = R._read_open_windows(c)
                    except RuntimeError as exc:
                        # This received startup refusal is safe to retry; transport failures are not.
                        if (not all_sections or getattr(c, '_pending', 0)
                                or str(exc) != 'Could not read application windows.'):
                            raise
                        windows = []
                    mains = [w for w in windows if w.get('class') == 'MainFrame'
                             and not R._code_execution.protected(c, w.get('key'))]
                    if mains or not all_sections:
                        break
                    _pause(c)
                if len(mains) != 1:
                    raise Failure('main_window_unavailable', 'Specify the application window explicitly.')
                window = mains[0]['key']
            reader = Reader(R, c, window)
            if not all_sections:
                return dict(ok=True, commands=reader.tree())
            # A failed refresh must not silently leave an older catalogue usable.
            cache.pop(window, None)
            catalogue = reader.scan()
            cache[window] = catalogue
            while len(cache) > MAX_WINDOWS:
                cache.popitem(last=False)
            if key is None:
                c._command_main_window = window
            return dict(page(catalogue, section, search, limit, offset), cached=False)
        finally:
            c._io_deadline = old_deadline
    except Failure as exc:
        return dict(ok=False, code=exc.code, error=str(exc), **exc.details)

# The transient functions menu is distinct from the persistent current-section
# panel. The latter must never be toggled by close_function_panel.
def _strict_menu(scope,main):
    import re
    import _check_observation as O
    import _ui_operations as U
    version=scope.S._vt(scope.S._conn_ver(scope.c))
    if version[:2]!=(8,3) and version[:3]!=(8,5,1):
        U.fail('menu_state_unavailable','The command-interface layout is not confirmed on this platform.')
    key=main['key']
    ci=O.descriptor(scope.observation().native(G.GET_COMMAND_INTERFACE,key=key,middle=scope.S.RC),
                    G.GET_COMMAND_INTERFACE,key)
    if not ci or ci.get('class')!='CI' or ci['key']!=key+'.CI':
        U.fail('menu_state_unavailable','The command-interface root is not confirmed.')
    items=scope.structure(ci['key'])
    if len(items)>MAX_ELEMENTS:
        U.fail('menu_state_unavailable','The command-interface structure is too large.')
    groups=[o for o in items if scope.S._collection_parent(o['key'])==ci['key']]
    allowed={'SubSystems','SWINOpened','SWINCSC','SWINFavorites','SWINHistory','SWINFP'}
    if any(o.get('class') not in allowed or o['key']!=ci['key']+'.'+o['class'] for o in groups):
        U.fail('menu_state_unavailable','The command-interface layout is not recognized.')
    if len(groups)!=len({o['key'] for o in groups}) or not any(o['class']=='SubSystems' for o in groups):
        U.fail('menu_state_unavailable','The section panel is not confirmed.')
    sections=[o for o in items if scope.S._collection_parent(o['key'])==ci['key']+'.SubSystems']
    id_of={}
    guid_pattern=r'[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}'
    for obj in sections:
        match=re.fullmatch(re.escape(ci['key']+'.SubSystems.CIButton[')+'('+guid_pattern+r')\]',obj['key'])
        if obj.get('class')!='CIButton' or not match or match[1].lower() in id_of:
            U.fail('menu_state_unavailable','Section descriptors do not match the supported layout.')
        id_of[match[1].lower()]=obj
    if not id_of:
        U.fail('menu_state_unavailable','No verified section descriptors were returned.')
    popup=next((o for o in groups if o['class']=='SWINFP'),None)
    selected=None
    descendants=[]
    if popup:
        descendants=[o for o in items if o['key'].startswith(popup['key']+'.')]
        guids=set()
        for obj in descendants:
            for part in obj['key'][len(popup['key'])+1:].split('.'):
                m=re.fullmatch(r'(?:CIGroup|CIButton)\[('+guid_pattern+r'):[^\]]+\]',part)
                if not m:
                    U.fail('menu_state_unavailable','The open menu does not identify one standard section.')
                guids.add(m[1].lower())
        if descendants:
            if len(guids)!=1 or next(iter(guids)) not in id_of:
                U.fail('menu_section_unavailable','The current section cannot be uniquely identified.')
            selected=id_of[next(iter(guids))]
    persistent=[o for o in items if o['key']==ci['key']+'.SWINCSC' or
                o['key'].startswith(ci['key']+'.SWINCSC.')]
    def exact(rows):
        return sorted((o['key'],o.get('handle') or '',o.get('title') or '',o.get('url') or '') for o in rows)
    return popup,selected,descendants,exact(persistent),exact(items)


def close_function_panel(scope,args,mode=None):
    import _ui_operations as U
    import tc1c
    import _window_closing as W
    import _ui_dialogs as D
    import _keyboard
    import _code_execution
    mode=scope.request.mode if mode is None else mode
    out=dict(ok=False,was_open=None,panel_closed=None,method='none',action_sent=False)
    try:
        state=scope.windows(all_forms=True)
        if D.known(state):
            U.fail('unexpected_dialog','Answer the active dialog before changing the menu.')
        mains=[o for o in state[0].values() if o['class']=='MainFrame' and not _code_execution.protected(scope.c,o['key'])]
        addr=None
        if args.get('ref') or args.get('key'):
            addr=scope.resolve({k:args[k] for k in ('ref','key') if args.get(k)},mode)
            key=addr['key']
            if addr.get('handle') is None and scope.witness.root_handle:
                addr['handle']=scope.witness.root_handle
            if key.startswith('HomePage['):
                key='MainFrame'+key[len('HomePage'):]
            mains=[o for o in mains if o['key']==key and (addr.get('handle') is None or addr['handle']==o.get('handle'))]
        if len(mains)!=1:
            U.fail('invalid_window','Address one live MainFrame for the command interface.')
        main=mains[0]
        menu=_strict_menu(scope,main)
        out['was_open']=menu[0] is not None
        if not menu[0]:
            out.update(ok=True,panel_closed=True)
            return out
        section=menu[1]
        out['panel_closed']=False
        if not section and not args.get('keyboard_fallback'):
            U.fail('menu_section_unavailable','The open menu is empty. keyboard_fallback=true permits one local Escape if the editor state is safe.')
        if not section and menu[2]:
            U.fail('menu_section_unavailable','The open section could not be identified.')
        # The native second click targets the already-open section, not a
        # form editor. 1C may refuse editor properties while that very popup
        # is open (status 9). Do not assume that a refusal proves clean input.
        # Known pending input always blocks both routes; only Escape needs
        # positive clean-editor evidence, as it could reach another control.
        if any(getattr(scope.c,key,None) for key in ('_pending_text_input','_pending_text_value','_pending_text_owner','_pending_area_edits')):
            U.fail('input_pending','Finish the tracked input before closing the functions menu.')
        if not section:
            if W.active_editor(scope,state):
                U.fail('input_pending','Finish the active editor before closing the functions menu.')
        else:
            try:
                forms=scope.forms_of(state[1]) if state[1] else []
                for form in forms:
                    if W.editor(scope,state[1],form):
                        U.fail('input_pending','Finish the active editor before closing the functions menu.')
                out['editor_state']='clean' if forms else 'no_form'
            except tc1c.OperationError as exc:
                if exc.status!=9:raise
                out['editor_state']='unavailable'
        fresh=scope.windows(all_forms=True)
        current=_strict_menu(scope,main)
        if U.signature(fresh[0])!=U.signature(state[0]) or not U.same(fresh[1],state[1]) or current[4]!=menu[4]:
            U.fail('menu_state_changed','The window or command interface changed before closing.')
        if section:
            out['method']='section_click'
            out['section']=section
            before=scope.sent
            with scope.menu_operation(state,main,menu[4]):
                for kind in ('action','commit'):
                    result=scope.c.send_cmd(G.CLICK_CI,section['key'],kind=kind,middle=b'',handle=section['handle'])
                    if not result.get('ok'):
                        U.fail('menu_close_refused','The selected section click was refused.')
            out['action_sent']=True
        else:
            out['method']='escape'
            # No new field/window activation. The current clean editor and
            # exact menu were observed; target the original active window.
            if W.active_editor(scope,fresh):
                U.fail('input_pending','The active editor changed before Escape.')
            with scope.menu_operation(state,main,menu[4]):
                _keyboard.send_shortcut(scope.S,scope.c,state[1]['key'],['ESC'])
            out['action_sent']=True
            U.record_loss(scope,'close_function_panel')
        scope.S._state['window_key']=None
        while True:
            after=scope.windows(all_forms=True)
            observed=_strict_menu(scope,main)
            if (U.signature(after[0])!=U.signature(state[0]) or not U.same(after[1],state[1]) or
                    menu[3]!=observed[3]):
                U.fail('window_changed','The window or persistent functions panel changed.',
                       window_changes=scope.changes(state,after))
            if not observed[0]:
                out.update(ok=True,panel_closed=True)
                return out
            if scope.deadline-time.monotonic()<=.15:
                U.fail('menu_not_closed','The functions menu is still open. No second toggle was sent.')
            scope.sleep(.1)
    except Exception as exc:
        if scope.unknown or scope.pair:
            out['action_sent']=None
            out['panel_closed']=None
        elif out['method']=='escape' and scope.os_sent is not False:
            out['action_sent']=scope.os_sent
        elif out['method']=='section_click' and scope.sent:
            out['action_sent']=True
        if out['action_sent'] and getattr(exc,'code',None)!='menu_not_closed':
            out['panel_closed']=None
        out.update(U.result_error(exc))
        return out
