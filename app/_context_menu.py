"""Resolve an exact context-menu command, without opening a popup."""
from types import SimpleNamespace

import tc1c
import guids as G
import _minor_ui as M
import _field_batches as B
import _selection_proof as P
import _check_observation as O
import _element_observation as E
import _selection_recording as R
import _find_pages
import _form_observation as F


OWNER_CLASSES = frozenset(('Group','Decoration','Table','Additional','EditField'))


def path_parts(index):
    if not isinstance(index, str):
        M.fail('invalid_menu_path', 'Use exact menu captions separated by newlines.')
    parts = index.replace('\r\n', '\n').split('\n')
    if len(parts) < 2 or any(not p or '\r' in p or '\x00' in p for p in parts):
        M.fail('invalid_menu_path', 'Use at least two nonempty menu captions separated by newlines.')
    return parts


def mode(S, c, key, handle, index):
    """Do not reinterpret a native form or spreadsheet's literal text."""
    cls = S._key_class(key)
    if cls == 'EditField':
        with B.observations(c):
            obj = S._ref_live_object(c, key)
        if obj and handle and obj.get('handle') != handle:
            M.fail('ref_unavailable', 'The original menu receiver was replaced.')
        if obj and obj.get('type') == 'SpreadsheetDocumentField':
            return False, M.version_error(S,c,'execute_choice_from_menu',{},kind=obj['type'],published=True)
        if M.multiline(index) and (not obj or not handle):
            M.fail('ref_unavailable', 'Find the original context menu owner again.')
        if M.multiline(index) and not obj.get('type'):
            M.fail('menu_receiver_type_unavailable','The field type is unknown. Address its confirmed ContextMenu root explicitly.')
    return M.multiline(index) and cls in OWNER_CLASSES | {'ContextMenu'}, None


def technical(S, root, chain):
    previous = root['key']
    result = []
    for node in chain:
        result.append(dict(segment=node['key'][len(previous)+1:],
                           **{'class':node['class'], 'type':node.get('type')}))
        previous = node['key']
    return result


def _root(scope, owner):
    obs = scope.observation()
    try:
        raw = obs.native(G.GET_CONTEXT_MENU, owner, middle=scope.S.RC)
        result = O.descriptor(raw,G.GET_CONTEXT_MENU,owner['key'])
    except (tc1c.OperationError, scope.S._checks.Failure) as exc:
        if isinstance(exc,tc1c.OperationError) and exc.status not in (8,10,11,12,13,17):
            raise
        if isinstance(exc,scope.S._checks.Failure) and exc.code not in ('value_unavailable','unsupported_element_type'):
            raise
        M.fail('context_menu_unavailable', 'The owner has no readable context menu.')
    if (not result or result.get('class') != 'ContextMenu' or not result.get('handle') or
            scope.S._collection_parent(result['key']) != owner['key']):
        M.fail('context_menu_unavailable', 'The owner has no unique addressable context menu.')
    scope.remember(result)
    return result


def resolve(scope, owner, parts, *, expected=None):
    S = scope.S
    root = _root(scope, owner)
    current, chain = root, []
    for i, caption in enumerate(parts):
        final = i == len(parts)-1
        nodes = scope.structure(current['key'],recursive=False,public=False)
        matches = [o for o in nodes if S._collection_parent(o['key']) == current['key'] and o.get('title') == caption]
        if len(matches) != 1:
            candidates = [{k:o.get(k) for k in ('name','title','class','type')} for o in matches[:8]]
            M.fail('ambiguous_menu_path' if matches else 'menu_path_not_found',
                   'A context-menu path component is missing or ambiguous.', component=caption,
                   level=i+1, candidates=candidates)
        node = matches[0]
        if (not node.get('handle') or node['key'] in {o['key'] for o in chain} or
                final and node.get('class') != 'Button' or
                not final and (node.get('class') != 'Group' or node.get('type') not in ('Popup','ButtonGroup'))):
            M.fail('invalid_menu_path', 'Intermediate components must be menu groups and the final component a button.',
                   component=caption, level=i+1)
        chain.append(node)
        current = node
    if expected is not None and technical(S,root,chain) != expected:
        M.fail('recorded_menu_changed', 'The recorded technical context-menu chain changed.')
    return root, chain


def logical_flags(scope, chain):
    obs = scope.observation()
    for node in chain:
        for guid, code in ((G.CURRENT_VISIBLE,'target_hidden'),(G.CURRENT_ENABLE,'target_disabled')):
            if not E.available(scope.S,scope.c,guid,'8.3.4' if node['class']=='Button' else None):
                M.fail('unsupported_platform_version','A required menu availability property is unavailable.')
            if not obs.flag(node,guid):
                M.fail(code,'The command or a parent menu group is not available.', component=node.get('title'))


def row_context(target):
    """Observe the table context without selecting rows or demanding a row for Add."""
    S,c,scope,owner = target.S,target.c,target.scope,target.obj
    key = owner['key'] if owner['class']=='Table' else S._table_owner(owner['key'])
    if not key:
        return None
    table = scope.lookup(key)
    if not table:
        M.fail('ref_unavailable','The context-menu table disappeared.')
    obs=scope.observation()
    item=O.descriptor(obs.native(G.GET_CURRENT_ITEM,table,middle=S.RC),G.GET_CURRENT_ITEM,key)
    # Use the same independent current-row proof as range selection. In
    # particular, grouped columns on 8.3 need an index-cell witness; an
    # unreadable row is not evidence that the table is empty.
    from _row_selection import Current
    witness=Current(SimpleNamespace(S=S,c=c,scope=scope,obj=table)).read(full=True)
    if witness.present is None:
        M.fail('current_row_unavailable','The context-menu table current row could not be verified.')
    # Only skip collection reads when current absence has been proved.
    # Some truly empty native tables cannot safely enumerate selected rows.
    rows = P.collection(S,c,table,exact_receiver=True) if witness.present else None
    identity = P.row_id(S,c,key) if witness.present else None
    if witness.present and (any(not row for row in rows) or
                            not (witness.named or witness.indexed or identity is not None)):
        # The native codec now preserves physical rows with no text pairs.
        # Their count does not establish the identities affected by a click.
        M.fail('row_identity_unavailable','The context-menu row identity cannot be verified.')
    selected = P.multiset(rows) if rows is not None else None
    return dict(table=(key,table.get('handle')),column=(item['key'],item.get('handle')) if item else None,
                current=witness,selected=selected,identity=identity)


def run(S,c,key,handle,index,*,expected_chain=None,force_owner=False):
    args=dict(key=key,handle=handle,index=index)
    try:
        parts=path_parts(index)
    except Exception as exc:
        return M.error(exc)

    def operation(scope):
        original_root=None
        if S._key_class(key)=='ContextMenu' and not force_owner:
            if not handle:
                M.fail('ref_unavailable','Find the original context menu again.')
            ancestors=tuple((k,h) for k in _find_pages.path(key)[:-1] if (h:=F.expected_handle(k)))
            prior=scope.step_proofs.get((key,handle))
            if prior is not None:
                lineage=dict(scope.step_lineages.get(key,()))
                if any(k in lineage and lineage[k]!=h for k,h in ancestors):
                    M.fail('ref_unavailable','The original context-menu ancestry changed.')
                ancestors=tuple(dict((*lineage.items(),*ancestors)).items())
                bound=M.U.BoundAddress(key,handle,prior,ancestors)
            else:
                bound=scope.pin_address(dict(key=key,handle=handle),current=False,ancestors=ancestors)
            original_root=scope.live(bound)
            owner=scope.lookup(S._collection_parent(key))
            if not owner or not owner.get('handle'):
                M.fail('context_menu_unavailable','The context-menu owner is unavailable.')
            target=M.Target(scope,owner['key'],owner['handle'])
        else:
            target=M.Target(scope,key,handle)
        if target.obj.get('class') not in OWNER_CLASSES:
            M.fail('unsupported_element_type','Address a context-menu owner or its ContextMenu root.')
        if original_root is None and not force_owner and target.obj.get('class')=='EditField' and (
                not target.obj.get('type') or target.obj['type']=='SpreadsheetDocumentField'):
            M.fail('menu_receiver_type_unavailable','The field no longer has a confirmed non-spreadsheet context-menu receiver type.')
        target.flags()
        target.pending()
        root,chain=resolve(scope,target.obj,parts,expected=expected_chain)
        if original_root is not None and not O.same(root,original_root):
            M.fail('ref_unavailable','The addressed context menu was replaced.')
        logical_flags(scope,chain)
        wanted=technical(S,root,chain)
        leaf=chain[-1]
        pinned=[scope.pin_address(o) for o in (root,*chain)]

        def verify(context):
            target.flags()
            target.pending()
            actual_root,actual_chain=resolve(scope,target.obj,parts,expected=expected_chain)
            if (not O.same(root,actual_root) or technical(S,actual_root,actual_chain)!=wanted or
                    len(actual_chain)!=len(chain) or any(not O.same(a,b) for a,b in zip(actual_chain,chain))):
                M.fail('menu_changed','The original context-menu path changed before the click.')
            for address in pinned:
                scope.live(address)
            logical_flags(scope,actual_chain)
            if row_context(target)!=context:
                M.fail('current_row_changed','The table context changed before the menu command.')

        def click():
            context=row_context(target)
            verify(context)
            with scope.final_guard(G.CLICK,leaf,lambda:verify(context)):
                M.pair(S,c,G.CLICK,leaf)
            S._state['window_key']=None
            out=dict(ok=True,target=key,index=index,mode='context_path',button_name=leaf.get('name'),menu_closed=None)
            if S.READBACK and M.safe(c):
                out.update(S._action_diagnostics.collect(S,c))
            return out

        step=R.minor_payload(target,'execute_choice_from_menu',{'index':index},mode='context_path',
                             receiver={k:target.obj.get(k) for k in ('class','type')},chain=wanted)
        return R.recorded_minor(S,c,scope,step,click)

    return M.composed(S,c,'execute_choice_from_menu',args,operation,context=True)
