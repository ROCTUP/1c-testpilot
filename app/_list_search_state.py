"""Passive observation of search additions of a particular form table."""
import tc1c
import _field_batches as B
import _check_observation as O
import _choice_search
from _checks import Failure as ObservationFailure
from _table_details import unsafe,transport_stamp


TYPES = {'SearchStringRepresentation': 'search_text',
         'ViewStatusRepresentation': 'status_items'}


def sources(S, nodes, form, table):
    out = []
    for obj in nodes:
        if (obj.get('class') != 'Additional' or obj.get('type') not in TYPES
                or B.owner(S,obj['key']) != form or not obj.get('handle')):
            continue
        owner = S._table_owner(obj['key'])
        if owner is not None and owner != table:
            continue
        out.append(dict(key=obj['key'],handle=obj['handle'],name=obj.get('name'),
                        role=TYPES[obj['type']],association='table' if owner==table else 'form_candidate'))
    return out


def observe(S,c,source):
    role = source['role']
    is_text = role == 'search_text'
    guid = S.G.GET_EDIT_TEXT if is_text else S.G.GET_VIEW_STATUS_ITEM_TEXTS
    result = dict(source,status='unavailable',text=None,items=None,code=None)
    if not S._guid_available(c,guid):
        return dict(result,code='unsupported_platform_version')
    try:
        raw = c.send_cmd(guid,source['key'],handle=source['handle'],kind='read',
                         middle=S.RS if is_text else S.RC)
        if not raw.get('ok'):
            if raw.get('status_code') == 7:
                raise B.Failure('target_unavailable','A search addition disappeared.')
            return dict(result,code=raw.get('code','search_source_unavailable'))
        value = (O.scalar(raw['raw'],guid,source['key'],'SearchStringRepresentation') if is_text
                 else _choice_search.decode_status(raw['raw'],source['key']))
        return dict(result,status='read',**({'text':value} if is_text else {'items':value}))
    except tc1c.OperationError as exc:
        if exc.status not in (8,10,11,12,13,17) or unsafe(c):
            raise
        return dict(result,code=exc.result().get('code','search_source_unavailable'))
    except (ValueError, ObservationFailure):
        if unsafe(c):
            raise
        return dict(result,code='search_source_unavailable')


def read(S,c,key,handle):
    result = dict(ok=False,target=key,search_text=None,status_items=None,
                  observation_complete=False,sources=[],candidates=[])
    if S._key_class(key) != 'Table':
        return dict(result,code='invalid_table',error='Search state requires a table.')
    try:
        form = B.owner(S,key)
        if not form:
            raise B.Failure('form_unavailable','The table has no addressable managed form.')
        window = S._cell_window(c)
        epoch = transport_stamp(c)
        if S._collection_parent(form) != window:
            raise B.Failure('inactive_form','The table is not on the active form.')
        def catalogue():
            if unsafe(c) or transport_stamp(c) != epoch:
                raise B.Failure('connection_changed','The table connection changed during observation.')
            S._cell_window(c,window)
            nodes = S._search_objects(c,form,strict=True)
            matches = [o for o in nodes if o['key']==key and o.get('class')=='Table' and o.get('handle')==handle]
            if len(matches)!=1:
                raise B.Failure('target_unavailable','The addressed table is no longer available.')
            B.require_result(S._table_page_error(c,key,strict=True,
                                                 objects={o['key']:o for o in nodes}) or dict(ok=True))
            return sources(S,nodes,form,key)
        first = catalogue()
        observed = [observe(S,c,source) for source in first]
        # Do not merge observations known to span different controls or values.
        if catalogue()!=first or [observe(S,c,source) for source in first]!=observed or catalogue()!=first:
            raise B.Failure('search_state_changed','The search controls changed while reading their state.')
        result['sources'] = [o for o in observed if o['association']=='table']
        result['candidates'] = [o for o in observed if o['association']=='form_candidate']
        channels = {}
        for role,slot in (('search_text','text'),('status_items','items')):
            entries = [o for o in result['sources'] if o['role']==role]
            values = [o[slot] for o in entries if o['status']=='read']
            if values and all(value==values[0] for value in values):
                result[role] = values[0]
                channels[role] = dict(complete=len(entries)==len(values))
            else:
                channels[role] = dict(complete=False,code='ambiguous_search_source' if values else 'search_source_unavailable')
        result['channels'] = channels
        result['observation_complete'] = not result['candidates'] and all(v['complete'] for v in channels.values())
        if not any(o['status']=='read' for o in observed):
            return dict(result,code='search_state_unavailable',error='No search-string or view-status source could be read.')
        return dict(result,ok=True)
    except Exception as exc:
        detail = exc.result() if isinstance(exc,tc1c.OperationError) else getattr(exc,'details',{})
        return dict(result,**{k:v for k,v in detail.items() if k not in result and k not in ('code','error')},
                    code=detail.get('code',getattr(exc,'code','search_state_unavailable')),error=str(exc))
