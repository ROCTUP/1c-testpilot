"""Shared proof of a safe end for read-only table traversals.

GotoNextRow at the last row of an editable table can start inserting a
row. Unknown read-only state is not permission to use that end probe.
"""
import tc1c
from inspect import getattr_static


def readonly(S, c, table):
    try:
        if S._guid_available(c, S.G.CURRENT_READONLY):
            return S._cell_flag(c, S.G.CURRENT_READONLY, table['key'], table['handle']) is True
    except tc1c.OperationError as exc:
        if exc.status not in (8, 10, 11, 12, 13, 17):
            raise
    return False


def leaf(S, table):
    """A last sibling is the end only if no displayed descendants follow."""
    address = {k: table[k] for k in ('key', 'handle')}
    r = S.tc_can_be_expanded(**address)
    if r.get('ok') is not True:
        return False
    if r.get('can_expand') is False:
        return True
    if r.get('can_expand') is True:
        r = S.tc_is_expanded(**address)
        return r.get('ok') is True and r.get('expanded') is False
    return False


def table_nodes(S,c,table):
    if getattr_static(S,'_search_objects',None) is None or not callable(getattr(c,'send_cmd',None)):
        return None
    try:
        return S._search_objects(c,table['key'],strict=True)
    except (ValueError, RuntimeError, tc1c.OperationError) as exc:
        if getattr(c,'_pending',0) or getattr(c,'_pending_uncertain',False) or isinstance(exc,TimeoutError):
            raise
        if isinstance(exc,tc1c.OperationError) and exc.status not in (8,10,11,12,13,17):
            raise
        return None


def folder_risk(S,table,mode,nodes):
    if mode is not None:
        return mode=='hierarchical_list'
    # A complete native table catalogue can expose the standard hierarchy
    # commands even when the view-mode menu itself isn't readable/visible.
    # Treat an unresolved hierarchy as a folder risk, not as a flat list.
    name=table['key'].rsplit('.Table[',1)[-1][:-1]
    suffixes=('РежимПросмотра','ViewMode','УровеньВверх','УровеньВниз',
              'КонтекстноеМенюУровеньВверх','КонтекстноеМенюУровеньВниз',
              'LevelUp','LevelDown','ContextMenuLevelUp','ContextMenuLevelDown')
    return any(o.get('name') in tuple(name+s for s in suffixes)
               and S._table_owner(o['key'])==table['key'] for o in (nodes or ()))


def view_mode(S, c, table, nodes=None):
    """Read the checked standard view-mode commands, never click them."""
    if nodes is None:
        nodes=table_nodes(S,c,table)
    if nodes is None:
        return None
    name = table['key'].rsplit('.Table[',1)[-1][:-1]
    modes = (('list', ('Список','List')), ('hierarchical_list', ('ИерархическийСписок','HierarchicalList')),
             ('tree', ('Дерево','Tree')))
    groups = [o for o in nodes if o.get('class') == 'Group' and o.get('type') == 'Popup'
              and o.get('name') in (name+'РежимПросмотра', name+'ViewMode')
              and S._table_owner(o['key']) == table['key']]
    if len(groups) != 1:
        return None
    group = groups[0]
    parent = S._collection_parent(group['key'])
    if not any(o.get('key') == parent and o.get('type') == 'CommandBar'
               and S._table_owner(parent) == table['key'] for o in nodes):
        return None
    checked = []
    for mode,suffixes in modes:
        choices = [o for o in nodes if o.get('class') == 'Button' and o.get('type') == 'CommandBarButton'
                   and o.get('handle') and S._collection_parent(o['key']) == group['key']
                   and o.get('name') in tuple(name+s for s in suffixes)]
        if len(choices) != 1 or not S._guid_available(c, S.G.CURRENT_CHECK):
            return None
        obj = choices[0]
        try:
            r = c.send_cmd(S.G.CURRENT_CHECK, obj['key'], handle=obj['handle'], kind='read', middle=S.RS)
            value = (tc1c.decode_bool(r['raw']) if r.get('ok') and
                     tc1c.decode_operation_status(r['raw'],S.G.CURRENT_CHECK,expected_receiver=obj['key']) == 0 else None)
        except tc1c.OperationError as exc:
            if exc.status not in (8,10,11,12,13,17):
                raise
            return None
        if type(value) is not bool:
            return None
        if value:
            checked.append(mode)
    return checked[0] if len(checked)==1 else None


def recording(S):
    return bool(getattr(S,'_state',{}).get('rec_active')) if getattr_static(S,'_state',None) is not None else False


def root(S, table, c=None, *, mode=None, exhausted=False):
    """Only a proved tree may use the native no-parent test.

    A hierarchical list uses that action to leave its current folder. For a
    flat range, use the already established previous-row boundary instead.
    """
    address = {k: table[k] for k in ('key', 'handle')}
    if mode is None and c is not None:
        mode = view_mode(S,c,table)
    if mode == 'tree':
        if recording(S):
            return False
        return S.tc_go_one_level_up(**address).get('status_code') == 12
    r = S.tc_can_be_expanded(**address)
    return exhausted and r.get('ok') is True and r.get('can_expand') is False


def modified(S, c, table):
    from _field_batches import owner
    key = owner(S, table['key'])
    obj = S._ref_live_object(c, key) if key else None
    if obj is None or not obj.get('handle'):
        return None
    return S._cell_flag(c, S.G.CURRENT_MODIFIED, obj['key'], obj['handle'])
