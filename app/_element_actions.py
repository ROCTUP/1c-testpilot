"""Published, receiver-specific action routes; no trial execution."""
from collections import defaultdict
import ipaddress
import os
import socket
import sys

import _element_observation as O
from _element_action_catalog import CATALOG
import _checks as C
import _code_execution as E
import _html_dom
import _html_desktop
import _refs
import _diagnostic_reads as _diag
import _snapshots
import tc1c


# These compositions explicitly resolve a ManagedForm; a native ordinary
# form can still support the individual platform methods, but not these routes.
MANAGED_OWNER = frozenset(('read_fields', 'set_fields', 'check_fields', 'check_rows', 'check_row_count',
    'check_choice_list', 'check_cells', 'select_value', 'select_values', 'get_value_types', 'get_context', 'create_snapshot',
    'set_row_values', 'add_rows', 'search', 'get_list_search_fields', 'get_list_search_state', 'search_advanced', 'clear_list_search',
    'get_list_settings', 'get_list_settings_fields', 'set_list_settings', 'output_list', 'reset_list_settings', 'select_rows'))


def local_desktop(client):
    if sys.platform not in ('win32', 'linux', 'darwin'):
        return False
    if sys.platform == 'linux' and not (vars(client).get('_isolated_process') or os.environ.get('DISPLAY')):
        return False
    try:
        peer = ipaddress.ip_address(client.s.getpeername()[0].split('%', 1)[0])
        if getattr(peer, 'ipv4_mapped', None) is not None:
            peer = peer.ipv4_mapped
        if peer.is_loopback:
            return True
        import psutil
        return any(ipaddress.ip_address(a.address.split('%', 1)[0]) == peer
                   for addresses in psutil.net_if_addrs().values() for a in addresses
                   if a.family in (socket.AF_INET, socket.AF_INET6))
    except (AttributeError, OSError, ValueError, TypeError):
        return False


def features(S, client):
    service = vars(client).get('_testpilot_service') or {}
    result = set(service.get('capabilities', ()))
    if not _diag.supported(S,client) or not service.get('html_instance') or not S._connections.client_connected(client):
        result.difference_update(_diag.CAPABILITIES)
    desktop = vars(client).get('_html_desktop_socket')
    proven_desktop = desktop[1] if desktop and desktop[0] is getattr(client, 's', None) else frozenset()
    # Desktop capabilities are process-specific. Do not borrow the server's
    # feature union or start a native helper just to list a possible action.
    result.difference_update(_html_desktop.FEATURES - proven_desktop)
    if 'html_file_input' not in result:
        result.discard('html_file_picker')
    if 'html_screenshot' not in result:
        result.discard('html_point_click')
    if S._execution.get() is not None or E.SETTINGS.code:
        result.add('html_replacement')
    if local_desktop(client):
        result.add('local_keyboard')
    return result


def published(S, group, action):
    if action not in S._ACTIONS.get(group, {}):
        return False
    if S._execution.get() is not None:
        return action not in ('get_html_screenshot', 'click_html_point') or S.SCREENSHOTS
    mcp = S.mcp
    tool = mcp._tool_manager.get_tool(group)
    if group == 'tc_doc' and getattr(mcp, '_native_doc', None) is not None:
        tool = mcp.document_tool(mcp._visibility[1])
    elif group in ('tc_app','tc_form') and hasattr(mcp,'diagnostic_tool'):
        tool = mcp.diagnostic_tool(group,mcp._visibility[1] & _diag.CAPABILITIES)
    return tool is not None and action in getattr(tool.fn, '_published_actions', ())


def route_for(S, client, obj, action, capabilities=None):
    group = S._ACTION_GROUP.get(action)
    if not group or not published(S, group, action):
        return None
    if action in MANAGED_OWNER and not S._batches.owner(S, obj['key']):
        return None
    capabilities = features(S, client) if capabilities is None else capabilities
    cls, kind = obj.get('class'), obj.get('type')
    routes = []
    for route in CATALOG.get(action, ()):
        if route['cls'] != cls or (route['kinds'] is not None and kind not in route['kinds']):
            continue
        if (O.version(client) or O.BASE_VERSION) < S._vt(route['since']):
            continue
        if route['feature'] and route['feature'] not in capabilities:
            continue
        if route['condition'] == 'context_path' and (kind=='SpreadsheetDocumentField' or cls=='EditField' and not kind or not S._batches.owner(S,obj['key'])):
            continue
        if route['feature'] in ('html_dom','html_replacement') and not S._batches.owner(S,obj['key']):
            continue
        if route['feature'] == 'html_dom':
            required = _html_dom.ACTION_FEATURE.get(action)
            if required and required not in capabilities:
                continue
        if cls == 'EditField' and S._table_owner(obj['key']):
            if action in ('send_keys', 'set_fields', 'check_fields'):
                continue
            if action=='set_check':
                route = dict(route, condition='current_checkbox_column')
            elif action in ('input_text','clear','cancel_edit','get_edit_text','get_text','get_data_presentation',
                          'open_drop_list','close_drop_list','drop_list_is_open','choose_from_drop_list',
                          'execute_choice_from_choice_list','select_option'):
                route = dict(route, condition='active_column_editor')
        routes.append(route)
    # Prefer a proved direct route over a conditional alternative.
    return min(routes, key=lambda x: (x['condition'] is not None, x['addressing'] is not None)) if routes else None


def addressing(value, mode):
    if value is None or mode == 'id':
        return value
    if isinstance(value, dict):
        return {k: addressing(v, mode) if k == 'target' else v for k, v in value.items()}
    if value == 'root_ref':
        return 'root_key'
    if value == 'ref':
        return 'key/handle'
    if value.endswith('.ref'):
        return value[:-3] + 'key/handle'
    return value


def catalogue(S, client, obj):
    capabilities = features(S, client)
    actions = defaultdict(list)
    routes = {}
    conditional = []
    for action in sorted(CATALOG):
        route = route_for(S, client, obj, action, capabilities)
        if route is None:
            continue
        group = S._ACTION_GROUP[action]
        if route['condition']:
            conditional.append(dict(tool=group, action=action, reason=route['condition']))
        else:
            actions[group].append(action)
        if route['addressing'] is not None:
            routes[action] = addressing(route['addressing'], S._address_mode())
    out = dict(ok=True, element={k:obj.get(k) for k in ('key','handle','name','class','type')},
               actions=dict(sorted(actions.items())))
    if routes:
        out['addressing'] = routes
    if conditional:
        out['conditional'] = conditional
    if obj.get('class') in ('EditField','Group','Additional') and obj.get('type') is None:
        out['note'] = 'The element kind is unknown; only established general routes are shown.'
    elif O.version(client) is None:
        out['note'] = 'The client version is unknown; version-specific routes are omitted.'
    elif any(item['action']=='select_value' for item in conditional):
        out['note'] = ('For an existing value prefer select_value; use match with exact displayed column titles and '
                       'search_in_choice=true for large choice lists. For a field containing several accepted values, '
                       'use select_values. These conditional routes validate the actual choice surface when called.')
    return out


def read_actions(S, client, key, handle):
    try:
        with O.observing(S, client, 'get_element_actions') as reader:
            obj = reader.lookup(key, handle)
            reader.verify()
            return catalogue(S, client, obj)
    except (C.Failure, _snapshots.Failure, E.Failure, _refs.RefError, tc1c.OperationError,
            OSError, RuntimeError, ValueError) as exc:
        return O.failure(exc)


CALENDAR_ACTIONS = frozenset(('goto_date','calendar_next_month','calendar_next_year',
                             'calendar_previous_month','calendar_previous_year'))


def recommendation(S, client, action, result, obj):
    """A narrow, evidence-based alternative for a type refusal."""
    if result.get('ok') is not False or result.get('suggested_action') or result.get('suggested_call'):
        return result
    if not obj or not client or result.get('code') != 'unsupported_element_type':
        return result
    kind = obj.get('type')
    if action in CALENDAR_ACTIONS and kind == 'InputField' and route_for(S, client, obj, 'input_text'):
        return dict(result, suggested_action='input_text',
                    suggestion='For an ordinary date input, enter the date as text and read it back with get_text.')
    return result
