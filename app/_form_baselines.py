"""Portable, explicit expected form state, independent of live snapshot IDs."""
from collections import Counter
from contextlib import nullcontext
from types import SimpleNamespace
import json
import time
from pydantic import TypeAdapter,ValidationError

import _reference_common as C
import _reference_files as Files
import _form_observation as F
import _snapshot_history as H
import _snapshots as N
import _check_matching as M
import _checks
import _check_observation as O
import _check_tables as T
import _selection_proof as P
import _refs
import tc1c
import guids as G


FORMAT='testpilot.form-baseline'
PROPERTIES=(*N.PROPERTIES,'modified','pages','title')
PORTABLE_PROFILES=('structure','availability','field_values')
TEXT=TypeAdapter(M.TextExpectation)


def selector(value,*,saved=False):
    C.keys(value,('name','class','type','path'),('name',),name='element selector')
    C.text(value['name'],'selector.name')
    for k in ('class','type'):
        if k in value and value[k] is not None:C.text(value[k],'selector.'+k)
    if 'path' in value:
        path=value['path']
        if not isinstance(path,list) or not path or len(path)>80:C.fail('invalid_arguments','selector.path must contain class/name pairs.')
        for pair in path:
            if not isinstance(pair,list) or len(pair)!=2:C.fail('invalid_arguments','selector.path must contain class/name pairs.')
            for part in pair:C.text(part,'selector.path')
        if path[-1][1]!=value['name'] or value.get('class') and path[-1][0]!=value['class']:
            C.fail('invalid_arguments','The element name/class and its relative path disagree.')
    if saved and (not value.get('class') or len(value['name'])==36 and value['name'].count('-')==4):
        C.fail('invalid_baseline','A saved selector requires a stable name and element class.')
    if saved and any(len(n)==36 and n.count('-')==4 for _,n in value.get('path',())):
        C.fail('invalid_baseline','A saved path cannot contain instance identifiers.')
    return value


def validate_save(args):
    if args.get('read_profile') is not None:C.enum(args['read_profile'],'read_profile',PORTABLE_PROFILES)
    if args.get('properties') is not None:
        C.unique_strings(args['properties'],'properties',nonempty=False)
        if set(args['properties'])-set(PROPERTIES):C.fail('invalid_arguments','Specify portable properties: '+', '.join(PROPERTIES))
    if args.get('properties') is not None and args.get('read_profile') is not None:C.fail('invalid_arguments','Use read_profile or properties, not both.')
    if args.get('elements') is not None:
        values=args['elements']
        if not isinstance(values,list) or not values or len(values)>10000:C.fail('invalid_arguments','elements must contain exact element selectors.')
        for item in values:selector(item)
        if len({C.encoded(x) for x in values})!=len(values):C.fail('invalid_arguments','Duplicate element selector.')
    for prop in ('visible_only','include_commands','include_tables','overwrite'):
        if args.get(prop) is not None:C.boolean(args[prop],prop)
    if args.get('max_rows') is not None:C.integer(args['max_rows'],'max_rows',1,10000)
    C.enum(args['structure_mode'],'structure_mode',('equals','contains'))
    ignore=args.get('ignore') if args.get('ignore') is not None else []
    if not isinstance(ignore,list) or len(ignore)>10000:C.fail('invalid_arguments','ignore must contain element rules.')
    for rule in ignore:
        C.keys(rule,('element','properties','subtree'),('element',),name='ignore rule');selector(rule['element'])
        if ('properties' in rule)==('subtree' in rule):C.fail('invalid_arguments','Choose ignored properties or subtree.')
        if 'properties' in rule and set(C.unique_strings(rule['properties'],'ignore.properties'))-set(PROPERTIES):C.fail('invalid_arguments','Unknown ignored property.')
        if 'subtree' in rule and rule['subtree'] is not True:C.fail('invalid_arguments','subtree must be true.')
    rules=args.get('table_rules')
    if rules is not None:
        if args.get('include_tables') is False or not isinstance(rules,list) or not rules or len(rules)>1000:
            C.fail('invalid_arguments','table_rules requires include_tables and a nonempty list.')
        if args.get('include_tables') is not True and not args.get('snapshot_id'):
            C.fail('invalid_arguments','Enable include_tables=True to save table rules.')
        for rule in rules:validate_rule(rule,historical=bool(args.get('snapshot_id')))


def validate_rule(rule,*,historical=False):
    C.keys(rule,('table','columns','column_by','capture_scope','scope','mode','ordered','row_key','max_rows'),('table',),name='table rule')
    selector(rule['table'])
    C.enum(rule.get('column_by','name'),'column_by',('name','title'))
    scope=C.enum(rule.get('scope','all'),'scope',('all','current','selected'))
    capture=C.enum(rule.get('capture_scope',scope),'capture_scope',('all','current','selected','observed'))
    mode=C.enum(rule.get('mode','equals'),'mode',('equals','contains'))
    if capture!=scope and not (mode=='contains' and scope=='all' and capture in ('current','selected','observed')):
        C.fail('invalid_arguments','Only contains/all may use a different capture_scope.')
    if capture=='observed' and (not historical or mode!='contains' or scope!='all'):
        C.fail('invalid_arguments','capture_scope=observed requires snapshot_id and contains/all.')
    ordered=C.boolean(rule.get('ordered',False),'ordered')
    if ordered and (scope=='selected' or capture in ('selected','observed')):C.fail('invalid_arguments','Selected/observed rows have no guaranteed order.')
    if 'columns' in rule and rule['columns'] is not None:C.unique_strings(rule['columns'],'columns')
    if rule.get('row_key') is not None:C.unique_strings(rule['row_key'],'row_key')
    if 'max_rows' in rule:C.integer(rule['max_rows'],'max_rows',1,10000)


def _expected_text(value):
    try:return TEXT.validate_python(value,strict=True)
    except ValidationError:C.fail('invalid_baseline','A text expectation is not valid.')


def validate_file(data):
    """All file schema validation precedes any UI read."""
    try:
        C.keys(data,('format','schema_version','form','observation','ignore','elements','state','tables'),
               ('format','schema_version','form','observation','ignore','elements','state','tables'),name='baseline')
        if data['format']!=FORMAT or type(data['schema_version']) is not int or data['schema_version']!=1:
            C.fail('invalid_baseline','Unsupported form baseline format or schema_version.')
        form=C.keys(data['form'],('form_name','form_identity'),name='baseline form')
        if set(form)=={'form_identity'} and form['form_identity']=='explicit':pass
        elif set(form)=={'form_name'}:C.text(form['form_name'],'form_name')
        else:C.fail('invalid_baseline','Invalid or conflicting form identity.')
        o=C.keys(data['observation'],('root','properties','visible_only','include_commands','structure_mode','selection'),
                 ('root','properties','visible_only','include_commands','structure_mode','selection'),name='observation')
        if o['root'] is not None:selector(o['root'],saved=True)
        C.unique_strings(o['properties'],'properties',nonempty=False)
        C.boolean(o['visible_only'],'visible_only');C.boolean(o['include_commands'],'include_commands')
        if type(data['ignore']) is not list:C.fail('invalid_baseline','Invalid ignore rules.')
        opts=dict(properties=o['properties'],elements=o['selection'],visible_only=o['visible_only'],
                  include_commands=o['include_commands'],structure_mode=o['structure_mode'],ignore=data['ignore'])
        validate_save(opts)
        if o['selection'] is not None:
            for s in o['selection']:selector(s,saved=True)
        for rule in data['ignore']:selector(rule['element'],saved=True)
        if not isinstance(data['elements'],list) or len(data['elements'])>10000:C.fail('invalid_baseline','Invalid baseline elements.')
        seen=set()
        for node in data['elements']:
            C.keys(node,('selector','properties'),('selector','properties'),name='baseline element')
            selector(node['selector'],saved=True);key=C.encoded(node['selector'])
            if o['structure_mode']=='equals' and not node['selector'].get('path'):
                C.fail('invalid_baseline','Exact structure requires a portable element path.')
            if key in seen:C.fail('invalid_baseline','Duplicate baseline element.')
            seen.add(key)
            props=node['properties']
            C.keys(props,('visible','enabled','readonly','presentation','title'),name='baseline properties')
            if props.keys()-set(o['properties']):C.fail('invalid_baseline','A property is outside the saved observation.')
            for prop,val in props.items():
                if prop in N.FLAGS:C.boolean(val,prop)
                elif prop=='title':C.text(val,prop,empty=True,limit=1000000)
                else:_expected_text(val)
        state=C.keys(data['state'],('modified','pages'),name='form state')
        if state.keys()-set(o['properties']):C.fail('invalid_baseline','Form state is outside the saved observation.')
        if set(state)!=set(o['properties'])&{'modified','pages'}:C.fail('invalid_baseline','A requested form state property is missing.')
        if 'modified' in state:C.boolean(state['modified'],'modified')
        if 'pages' in state:
            if not isinstance(state['pages'],list) or len(state['pages'])>10000:C.fail('invalid_baseline','Invalid page state.')
            pagekeys=set()
            for item in state['pages']:
                C.keys(item,('group','page'),('group','page'),name='page state');selector(item['group'],saved=True);selector(item['page'],saved=True)
                k=C.encoded(item['group'])
                if k in pagekeys:C.fail('invalid_baseline','Duplicate page group.')
                pagekeys.add(k)
        if not isinstance(data['tables'],list) or len(data['tables'])>1000:C.fail('invalid_baseline','Invalid table list.')
        seen=set()
        for table in data['tables']:
            C.keys(table,('selector','columns','capture_scope','evidence','scope','mode','ordered','row_key','max_rows','rows','expected_count'),
              ('selector','columns','capture_scope','evidence','scope','mode','ordered','row_key','max_rows','rows'),name='baseline table')
            selector(table['selector'],saved=True)
            if table['selector']['class']!='Table':C.fail('invalid_baseline','A table rule requires a Table selector.')
            evidence=C.enum(table['evidence'],'evidence',('bulk_observation','verified_observation'))
            if (evidence=='bulk_observation')!=(table['capture_scope']=='observed'):C.fail('invalid_baseline','Row evidence and capture_scope disagree.')
            k=C.encoded(table['selector'])
            if k in seen:C.fail('invalid_baseline','Duplicate table selector.')
            seen.add(k)
            validate_rule(dict(table=table['selector'],capture_scope=table['capture_scope'],scope=table['scope'],
                         mode=table['mode'],ordered=table['ordered'],max_rows=table['max_rows']),historical=True)
            cols=table['columns']
            if not isinstance(cols,list) or not cols or len(cols)>10000:C.fail('invalid_baseline','Invalid baseline columns.')
            ids=set();colseen=set()
            for column in cols:
                C.keys(column,('id','selector','title'),('id','selector','title'),name='baseline column')
                C.text(column['id'],'column.id');selector(column['selector'],saved=True)
                if column['selector']['class']!='EditField':C.fail('invalid_baseline','A column requires an EditField selector.')
                if column['title'] is not None:C.text(column['title'],'column.title',empty=True,limit=1000000)
                k=C.encoded(column['selector'])
                if column['id'] in ids or k in colseen:C.fail('invalid_baseline','Duplicate baseline column.')
                ids.add(column['id']);colseen.add(k)
            row_key=[] if table['row_key'] is None else C.unique_strings(table['row_key'],'row_key')
            if row_key:
                if not set(C.unique_strings(row_key,'row_key'))<=ids:C.fail('invalid_baseline','Unknown row_key column.')
            rows=table['rows']
            if not isinstance(rows,list) or len(rows)>table['max_rows']:C.fail('invalid_baseline','Invalid baseline rows.')
            if table['capture_scope']=='current' and len(rows)>1:C.fail('invalid_baseline','A current-row baseline may contain at most one row.')
            if table['mode']=='equals' and (type(table.get('expected_count')) is not int or table['expected_count']!=len(rows)):
                C.fail('invalid_baseline','The exact row count must describe the saved rows.')
            if table['mode']=='contains' and not rows:C.fail('invalid_baseline','An empty contains baseline proves no table content.')
            if table['mode']=='contains' and 'expected_count' in table:C.fail('invalid_baseline','Contains does not assert an exact row count.')
            keys=set()
            for row in rows:
                if type(row) is not dict or set(row)!=ids:C.fail('invalid_baseline','Every baseline row must cover the specified columns.')
                for v in row.values():_expected_text(v)
                if row_key:
                    if any(type(row[k]) is not str for k in row_key):C.fail('invalid_baseline','row_key requires exact strings.')
                    key=tuple(row[k] for k in row_key)
                    if key in keys:C.fail('invalid_baseline','Duplicate expected row_key.')
                    keys.add(key)
        return data
    except C.Failure as exc:
        if exc.code=='invalid_baseline':raise
        C.fail('invalid_baseline',str(exc))


def load_file(S,source):
    budget=S._snapshot_storage().memory_bytes
    if source.size>budget//4:
        C.fail('resource_limit','The JSON baseline is too large for the comparison memory budget.')
    with source.path.open('rb') as stream:data=stream.read(source.size+1)
    if len(data)!=source.size:C.fail('file_changed','The confirmed baseline copy changed.')
    return validate_file(C.json_loads(data,budget=budget))


class Scope:
    def __init__(self,S,history):
        self.S,self.h=S,history
        self.nodes=history.nodes;self.elements=history.elements
        self.by_name={}
        for key,node in self.nodes.items():self.by_name.setdefault(node.get('name'),[]).append(key)

    def path(self,key):
        out=[]
        while key!=self.h.form_key and key in self.nodes:
            node=self.nodes[key];name=node.get('name');cls=node.get('class')
            if not name or not cls or (len(name)==36 and name.count('-')==4):return None
            out.append([cls,name]);key=self.S._collection_parent(key)
        return list(reversed(out)) if key==self.h.form_key and out else None

    def canonical(self,key,*,strict=True):
        node=self.nodes[key];name=node.get('name');cls=node.get('class');path=self.path(key)
        if not name or not cls or (len(name)==36 and name.count('-')==4) or (path is None and (strict or len(self.by_name.get(name,()))!=1)):
            C.fail('baseline_selector_unavailable','The element has no unique portable selector.',name=name)
        value=dict(name=name,**{'class':cls},type=node.get('type'))
        if path:value['path']=path
        return value

    def resolve(self,value,*,required=True,portable=False,keys=None):
        candidates=[k for k in self.by_name.get(value['name'],()) if (keys is None or k in keys) and all(
            self.nodes[k].get(p)==v for p,v in value.items() if p in ('class','type') and v is not None)]
        path=value.get('path')
        if path is not None and (len(candidates)!=1 or not portable):candidates=[k for k in candidates if self.path(k)==path]
        if len(candidates)==1:return candidates[0]
        if len(candidates)>1:C.fail('baseline_selector_ambiguous','A portable selector is ambiguous.',selector=value)
        if required:C.fail('baseline_element_unavailable','A requested element is unavailable.',selector=value)
        return None

    def ignore(self,rules):
        result=[];excluded=set();props={}
        for rule in rules or ():
            key=self.resolve(rule['element'],keys=self.elements)
            sel=self.canonical(key)
            if rule.get('subtree'):
                excluded.update(k for k in self.elements if k==key or k.startswith(key+'.'))
                result.append(dict(element=sel,subtree=True))
            else:
                values=sorted(rule['properties']);props.setdefault(key,set()).update(values)
                result.append(dict(element=sel,properties=values))
        return result,excluded,props


def history_for(S,current,form):
    return H.History(S,dict(snapshot_id='capture',key=form['key'],handle=form.get('handle'),form_title=form.get('title')),current)


def ignored_saved(sel,rules):
    """Apply edited portable ignore rules to expectations as well as actual."""
    ignored=set();path=sel.get('path') or []
    for rule in rules:
        target=rule['element'];ancestor=target.get('path')
        same=all(sel.get(k)==target[k] for k in ('name','class','type') if target.get(k) is not None)
        same=same and (ancestor is None or path==ancestor)
        if rule.get('subtree'):
            if same or ancestor and path[:len(ancestor)]==ancestor:
                return True,ignored
            if ancestor is None and [target.get('class'),target['name']] in path:
                return True,ignored
        elif same:ignored.update(rule['properties'])
    return False,ignored


def live_history(S,c,form,window,opts,root_key,*,saving=None,expected=None):
    props=[p for p in opts['properties'] if p!='title']
    spec=F.Spec.make(None,props,root_key,opts['visible_only'],opts['include_commands'],False,500)
    def projection(obs,selected):
        elements={key:obs.nodes[key] for key in selected}
        scope=Scope(S,SimpleNamespace(nodes=obs.nodes,elements=elements,form_key=form['key']))
        if saving is not None:
            keys=set(selected)
            if saving.get('elements') is not None:
                keys={scope.resolve(sel,keys=keys) for sel in saving['elements']}
            _,excluded,ignored=scope.ignore(saving.get('ignore'))
            return {k:set(props)-ignored.get(k,set()) for k in keys-excluded}
        result={}
        if expected is not None:
            exclude=set();ignore_props={}
            for rule in expected['ignore']:
                key=scope.resolve(rule['element'],required=False,portable=True,keys=elements)
                if key is None:continue
                if rule.get('subtree'):exclude.update(k for k in elements if k==key or k.startswith(key+'.'))
                else:ignore_props.setdefault(key,set()).update(rule['properties'])
            for node in expected['elements']:
                omitted,ignored=ignored_saved(node['selector'],expected['ignore'])
                if omitted:continue
                key=scope.resolve(node['selector'],required=False,portable=True,keys=elements)
                if key is not None and key not in exclude:result[key]=set(node['properties'])-ignored-ignore_props.get(key,set())
        return result
    current,_=F.prepare_capture(S,c,form,window,spec,
        property_projection=projection if saving is not None or expected is not None else None)
    return history_for(S,current,form)


def _opts(args,history=None):
    if history is None:
        defaults=dict(visible_only=False,include_commands=True,include_tables=False,max_rows=500)
        properties=list(F.PROFILES['field_values'])
    else:
        saved=history.summary()['observation']
        defaults=dict(visible_only=saved.get('visible_only',False),include_commands=saved.get('include_commands',True),
            include_tables=history.options['include_tables'],max_rows=history.options['max_rows'])
        properties=[p for p in history.properties if p in PROPERTIES]
    if args.get('read_profile') is not None:properties=list(F.PROFILES[args['read_profile']])
    if args.get('properties') is not None:properties=list(args['properties'])
    if history is not None and (set(properties)-set(history.properties)-{'title'}):C.fail('invalid_baseline_scope','The snapshot did not capture the requested properties.')
    for k,v in defaults.copy().items():
        if args.get(k) is not None:
            if history is not None and ((k=='visible_only' and v and args[k] is False) or
                    (k in ('include_commands','include_tables') and not v and args[k]) or k=='max_rows' and args[k]>v):
                C.fail('invalid_baseline_scope','The historical observation cannot be expanded.')
            defaults[k]=args[k]
    if args.get('table_rules') is not None and not defaults['include_tables']:
        C.fail('invalid_baseline_scope','The observation does not contain table rows.')
    return dict(defaults,properties=[p for p in PROPERTIES if p in properties],structure_mode=args['structure_mode'])


def selected_keys(scope,args,opts):
    keys=set(scope.elements)
    if args.get('elements') is not None:
        picked=[scope.resolve(s,keys=keys) for s in args['elements']]
        if len(set(picked))!=len(picked):C.fail('invalid_arguments','Multiple selectors identify the same element.')
        keys=set(picked)
    if opts['visible_only']:
        # A saved visible_only projection is already filtered; if narrowing
        # it here, require a witnessed visibility property/page state.
        if not (scope.h.spec or {}).get('visible_only'):
            for k in list(keys):
                hidden=False;cur=k
                pages={x['key']:x.get('current_page_key') for x in scope.h.context.get('pages',[])}
                while cur in scope.elements:
                    item=scope.elements[cur]
                    if item.get('visible') is False:hidden=True;break
                    if item.get('type')=='Page':
                        group=scope.S._collection_parent(cur)
                        if group in pages and pages[group]!=cur:hidden=True;break
                    if item.get('visible') is None and scope.h.status(cur,'visible') not in ('read','skipped'):
                        C.fail('invalid_baseline_scope','The historical visibility projection is unavailable.')
                    cur=scope.S._collection_parent(cur)
                if hidden:keys.remove(k)
    if not opts['include_commands']:
        for k in list(keys):
            cur=k
            while cur in scope.nodes and cur!=scope.h.form_key:
                if F.Observer.command(scope.nodes[cur]):keys.discard(k);break
                cur=scope.S._collection_parent(cur)
    return keys


def node_properties(scope,key,properties,ignored,*,saving):
    item=scope.elements[key];out={};unknown=[]
    for prop in properties:
        if prop in ('modified','pages') or prop in ignored:continue
        status=scope.h.status(key,prop);value=item.get(prop)
        if prop=='title':
            if type(value) is str:out[prop]=value
            else:unknown.append(prop)
        elif status=='read' and (type(value) is bool if prop in N.FLAGS else type(value) is str):out[prop]=value
        elif status=='skipped':continue
        else:unknown.append(prop)
    if saving and unknown:C.fail('baseline_scope_unverified','A requested element property was not observed.',selector=scope.canonical(key,strict=False),properties=unknown)
    return out,unknown


def state(scope,properties,excluded=()):
    out={}
    if 'modified' in properties:
        value=scope.h.context.get('modified')
        if type(value) is not bool:C.fail('baseline_scope_unverified','The form modified state is unavailable.')
        out['modified']=value
    if 'pages' in properties:
        if 'pages' not in scope.h.context:C.fail('baseline_scope_unverified','The page state was not captured.')
        pages=[]
        for item in scope.h.context['pages']:
            if item['key'] in excluded:continue
            current=item.get('current_page_key')
            if current not in scope.nodes:C.fail('baseline_scope_unverified','An active page was not confirmed.')
            pages.append(dict(group=scope.canonical(item['key']),page=scope.canonical(current)))
        out['pages']=sorted(pages,key=C.encoded)
    return out


def table_columns(scope,table,rule,obs=None,saved_columns=None,*,portable=True):
    S=scope.S;nodes=obs.nodes if obs else scope.nodes
    leaves=[o for o in nodes.values() if o.get('class')=='EditField' and S._table_owner(o['key'])==table]
    titles=Counter(o.get('title') for o in leaves);names=Counter(o.get('name') for o in leaves)
    result=[]
    if saved_columns is not None:
        selected=[]
        for item in saved_columns:
            key=scope.resolve(item['selector'],portable=True,keys={x['key'] for x in leaves})
            selected.append((item['id'],nodes[key],item))
    else:
        chosen=rule.get('columns');by=rule.get('column_by','name')
        if chosen is None:
            selected=[]
            for obj in leaves:
                if obs is not None:visible=obs.effective(obj,'visible')
                else:visible=scope.elements.get(obj['key'],{}).get('visible')
                if visible is False:continue
                if visible is not True:C.fail('baseline_scope_unverified','The visible column projection is unknown.',name=obj.get('name'))
                selected.append(obj)
        else:
            selected=[]
            for name in chosen:
                found=[o for o in leaves if o.get(by)==name]
                if len(found)!=1:C.fail('ambiguous_column' if found else 'column_unverified','A requested column is not uniquely available.',column=name)
                selected.append(found[0])
        selected=[('c'+str(i+1),o,None) for i,o in enumerate(sorted(selected,key=lambda o:o['key']))]
    for cid,o,saved in selected:
        title=o.get('title');name=o.get('name')
        if not name or names[name]!=1:C.fail('ambiguous_column','A technical column name is not unique.',column=name)
        bulk=bool(title and titles[title]==1)
        if not bulk and S._collection_parent(o['key'])!=table:C.fail('column_read_unavailable','Grouped columns with ambiguous titles cannot be independently read.',column=name)
        descriptor=saved or dict(id=cid,title=title)
        if saved is None and portable:descriptor['selector']=scope.canonical(o['key'])
        result.append((descriptor,o,bulk))
    if not result:C.fail('column_unverified','No columns can be observed in the requested table.')
    return result


def project_map(raw,plan,reader=None):
    result={}
    for descriptor,obj,bulk in plan:
        v=raw.get(obj.get('title')) if bulk else None
        if not bulk:
            if reader is None:C.fail('column_read_unavailable','The saved selection cannot identify this column.',column=obj['name'])
            P.require_column(reader.S,reader.table,obj)
            v=P.current_cell(reader.S,reader.c,reader.table,obj['name'],exact_receiver=True,raw_value=True)
        if type(v) is not str:C.fail('column_read_unavailable','A required column value could not be read.',column=obj['name'])
        result[descriptor['id']]=P.plain(v)
    return result


def table_settings(rule,plan,limit):
    mode=rule.get('mode','equals');scope=rule.get('scope','all');capture=rule.get('capture_scope',scope)
    by=rule.get('column_by','name');row_key=rule.get('row_key')
    if row_key:
        names={c[1].get(by):c[0]['id'] for c in plan}
        if not set(row_key)<=set(names):C.fail('invalid_arguments','row_key must identify columns in the table rule.')
        row_key=[names[k] for k in row_key]
    return dict(capture_scope=capture,scope=scope,mode=mode,ordered=rule.get('ordered',False),
                row_key=row_key,max_rows=rule.get('max_rows',limit),columns=[p[0] for p in plan])


def verify_keys(rows,keys):
    if not keys:return True
    values=[tuple(r.get(k) for k in keys) for r in rows]
    return len(set(values))==len(values)


def observe_table(obs,table,plan,settings,scope):
    reader=T.Reader(obs,table);limit=settings['max_rows']
    if scope=='selected':
        raw=reader.selected();rows=[project_map(r,plan) for r in raw];complete=True
    elif scope=='current':
        raw=reader.current()
        if raw:
            modern=reader.S._guid_available(reader.c,G.GET_CURRENT_ROW)
            current_plan=[(d,o,bulk and modern) for d,o,bulk in plan]
            rows=[project_map(raw[0],current_plan,reader)]
        else:rows=[]
        complete=True
    else:
        # Only ambiguous individual columns require correlated per-row
        # reads. Ordinary title maps preserve the fast all-range proof.
        projected=any(not b for _,_,b in plan)
        if projected:
            def current(raw):
                witnessed=reader.current()
                if not witnessed or not reader.agrees(raw,witnessed[0]):C.fail('current_row_changed','The technical column row is not the traversed current row.')
                out=project_map(raw,plan,reader);reader.guard();return out
            reader.projector=current
        observed=[];complete=False;proved=False
        early=settings.get('mode')=='contains' and not settings.get('row_key') and 'rows' in settings
        def evaluate(values,lower,upper,full):
            nonlocal observed,complete,proved
            if full and upper==lower and len(values)==lower and lower<=limit:
                observed=values;complete=True
                return M.Outcome(True,True)
            if early:
                candidate=values[:limit] if projected else [project_map(r,plan) for r in values[:limit]]
                outcome=M.set_result(settings['rows'],candidate,mode='contains',ordered=settings['ordered'],
                    rows=True,lower=lower,upper=upper,complete=False,budget=obs.budget)
                if outcome.matched is True:
                    observed=values[:limit];proved=True
                    return M.Outcome(True,False)
            return M.Outcome(None,False)
        reader.all(evaluate,dict(max_rows=limit,ordered=settings['ordered'] or projected))
        rows=observed if projected else [project_map(r,plan) for r in observed]
        if not complete and not proved:C.fail('baseline_scope_unverified','The requested table projection could not be established.',name=table.get('name'))
    if len(rows)>limit:C.fail('baseline_scope_unverified','The table projection exceeds max_rows.',name=table.get('name'))
    if not settings['ordered']:rows.sort(key=C.encoded)
    return rows,complete


def ordered_table_rows(S,c,key,handle,column_names):
    """Certified technical-column values for the compatible CheckTable.

    A second, forward pass after a row count is not safe on an editable
    table: a selection handler can change the last-row boundary.
    """
    from _field_batches import owner
    session=_checks.Session(S,c,'check_rows',{})
    obs=O.Observation(session)
    token=_checks.ACTIVE.set(True);strict=tc1c.STRICT_COMPOSITION.set(True)
    try:
        form_key=owner(S,key)
        obs.form(form_key)
        table=obs.target(key,handle,cls='Table')
        scope=Scope(S,SimpleNamespace(nodes=obs.nodes,elements=obs.nodes,form_key=form_key))
        plan=table_columns(scope,key,dict(columns=column_names),obs,portable=False)
        settings=table_settings(dict(ordered=True),plan,10000)
        rows,full=observe_table(obs,table,plan,settings,'all')
        if not full:C.fail('table_end_unavailable','The complete ordered table could not be verified.')
        ids={descriptor['id']:obj['name'] for descriptor,obj,_ in plan}
        return dict(ok=True,row_count=len(rows),rows=[{ids[k]:v for k,v in row.items()} for row in rows],
                    **session.effects)
    except Exception as exc:
        info=exc if isinstance(exc,C.Failure) else _checks._exception(exc)
        return dict(ok=False,code=info.code,error=str(info),**dict(getattr(info,'details',{}),**session.effects))
    finally:
        try:session.finish()
        finally:_checks.ACTIVE.reset(token);tc1c.STRICT_COMPOSITION.reset(strict)


def live_tables(S,c,history,rules,opts,keys,*,baseline=None):
    scope=Scope(S,history);session=_checks.Session(S,c,'save_baseline' if baseline is None else 'check_baseline',{})
    obs=O.Observation(session)
    entries=[]
    found={};effects=[]
    token=_checks.ACTIVE.set(True);strict=tc1c.STRICT_COMPOSITION.set(True)
    error=None
    try:
        obs.form(history.form_key,history.entry.get('handle'))
        scope=Scope(S,SimpleNamespace(nodes={**scope.nodes,**obs.nodes},elements=scope.elements,form_key=history.form_key))
        if baseline is None:
            if rules is None:rules=[dict(table=scope.canonical(k)) for k in keys if scope.nodes[k].get('class')=='Table']
            for rule in rules:
                key=scope.resolve(rule['table'],keys=keys)
                table=obs.target(key,cls='Table');plan=table_columns(scope,key,rule,obs)
                settings=table_settings(rule,plan,opts['max_rows'])
                entries.append((table,plan,dict(settings,selector=scope.canonical(key))))
        else:
            for saved in baseline:
                key=scope.resolve(saved['selector'],portable=True,keys=keys)
                table=obs.target(key,cls='Table');plan=table_columns(scope,key,{},obs,saved['columns'])
                entries.append((table,plan,saved))
        if len({t['key'] for t,_,_ in entries})!=len(entries):C.fail('invalid_arguments','Duplicate table rule.')
        entries.sort(key=lambda item:((item[2]['capture_scope'] if baseline is None else item[2]['scope'])=='all',item[0]['key']))
        all_entries=[x for x in entries if (x[2]['capture_scope'] if baseline is None else x[2]['scope'])=='all']
        if len(all_entries)>1:
            C.fail('baseline_state_unstable','Several all-row scans cannot be jointly verified without repeating a potentially mutating traversal. Use separate table baselines or passive current/selected rules.')
        for table,plan,settings in entries:
            session.effects={}
            scope_name=settings['capture_scope'] if baseline is None else settings['scope']
            try:rows=observe_table(obs,table,plan,settings,scope_name)
            finally:effects.append(dict(table=table.get('name'),**session.effects))
            found[table['key']]=rows
        if all_entries and len(entries)>1:
            # Only passive current/selected witnesses can be repeated after
            # the mutating scan without invalidating its final observation.
            for table,plan,settings in reversed(entries):
                scope_name=settings['capture_scope'] if baseline is None else settings['scope']
                if scope_name=='all':continue
                session.effects={}
                try:again=observe_table(obs,table,plan,settings,scope_name)
                finally:effects.append(dict(table=table.get('name'),verification=True,**session.effects))
                if again!=found[table['key']]:C.fail('baseline_state_unstable','A table changed while other tables were read.',table=table.get('name'))
        session.guard()
    except Exception as exc:error=exc
    finally:
        try:
            session.finish()
        except Exception as exc:
            effects.append(dict(cleanup_error=getattr(exc,'code','recording_incomplete')))
            if error is None:error=exc
        finally:_checks.ACTIVE.reset(token);tc1c.STRICT_COMPOSITION.reset(strict)
    if error is not None:
        info=error if isinstance(error,C.Failure) else _checks._exception(error)
        raise C.Failure(info.code,str(info),**dict(getattr(info,'details',{}),table_effects=effects))
    return [(settings,*found[table['key']]) for table,_,settings in entries],effects


def historical_tables(scope,rules,opts,keys):
    if rules is None:rules=[dict(table=scope.canonical(k)) for k in keys if scope.nodes[k].get('class')=='Table']
    result=[];seen=set()
    for rule in rules:
        key=scope.resolve(rule['table'],keys=keys)
        if key in seen:C.fail('invalid_arguments','Duplicate table rule.')
        seen.add(key)
        table=scope.h.tables.get(key,{});proof=table.get('_row_evidence',{})
        if (table.get('status')!='read' or proof.get('strict_map') is not True or proof.get('count')!=len(table.get('rows') or [])):
            C.fail('baseline_scope_unverified','The snapshot lacks strict row evidence. Capture a new snapshot or save from the live form.',table=scope.nodes[key].get('name'))
        plan=table_columns(scope,key,rule);settings=table_settings(rule,plan,opts['max_rows'])
        capture=settings['capture_scope']
        if capture=='observed' and proof.get('selection_origin')=='bulk':pass
        elif capture=='all' and proof.get('all_coverage') is True:pass
        elif capture in ('selected','current') and proof.get('selection_origin')==capture:pass
        else:C.fail('baseline_scope_unverified','Use explicit capture_scope=observed, mode=contains, scope=all, or save the live complete table.',table=scope.nodes[key].get('name'))
        if settings['ordered'] and not proof.get('order_proof'):C.fail('baseline_scope_unverified','The saved row order is not proven.')
        rows=[project_map(row,plan) for row in table['rows']]
        if len(rows)>settings['max_rows']:C.fail('baseline_scope_unverified','The snapshot rows exceed the requested limit.')
        if not settings['ordered']:rows.sort(key=C.encoded)
        result.append((dict(settings,selector=scope.canonical(key)),rows))
    return result


def portable(scope,args,opts,table_results):
    keys=selected_keys(scope,args,opts)
    rules,excluded,ignored=scope.ignore(args.get('ignore'))
    keys-=excluded
    if scope.h.coverage!='verified' and args.get('elements') is None:
        C.fail('baseline_scope_unverified','The complete form structure was not verified.')
    nodes=[]
    for key in keys:
        selector_=scope.canonical(key,strict=opts['structure_mode']=='equals')
        values,_=node_properties(scope,key,opts['properties'],ignored.get(key,()),saving=True)
        nodes.append(dict(selector=selector_,properties=values))
    root=scope.h.root_key
    name=scope.nodes[scope.h.form_key].get('form_name')
    form=dict(form_name=name) if name else dict(form_identity='explicit')
    observation=dict(root=scope.canonical(root) if root!=scope.h.form_key else None,
       properties=opts['properties'],visible_only=opts['visible_only'],include_commands=opts['include_commands'],
       structure_mode=opts['structure_mode'],selection=(sorted([scope.canonical(scope.resolve(s,keys=scope.elements)) for s in args['elements']],key=C.encoded) if args.get('elements') is not None else None))
    tables=[]
    for settings,rows in table_results:
        if not verify_keys(rows,settings['row_key']):C.fail('invalid_baseline','The expected row_key is not unique.')
        if settings['mode']=='contains' and not rows:C.fail('baseline_scope_unverified','A nonempty observed example is required for contains.')
        item=dict(settings,rows=rows,evidence='bulk_observation' if settings['capture_scope']=='observed' else 'verified_observation')
        if settings['mode']=='equals':item['expected_count']=len(rows)
        tables.append(item)
    form_state=state(scope,opts['properties'],excluded)
    return validate_file(dict(format=FORMAT,schema_version=1,form=form,observation=observation,
              ignore=sorted(rules,key=C.encoded),elements=sorted(nodes,key=lambda n:C.encoded(n['selector'])),
              state=form_state,tables=sorted(tables,key=lambda t:C.encoded(t['selector']))))


def save(S,c,args,deadline):
    target=Files.manager_target(S,args['filename'],missing=True)
    previous=None
    # Refuse known conflicting destinations before native observations.
    if target.path.exists():
        if not args['overwrite']:C.fail('baseline_exists','The baseline already exists; overwrite is explicit.')
        with Files.manager_copy(S,args['filename'],deadline) as old:
            load_file(S,old)
            previous=(old.origin,old.sha256)
    historical=args.get('snapshot_id') is not None;effects=[]
    if historical:
        owner,_,_=N.identity(S);entry=S._snapshot_storage().get(args['snapshot_id'],owner)
        history=H.History(S,entry);opts=_opts(args,history);scope=Scope(S,history)
        keys=selected_keys(scope,args,opts);_,excluded,_=scope.ignore(args.get('ignore'));keys-=excluded
        table_results=historical_tables(scope,args.get('table_rules'),opts,keys) if opts['include_tables'] else []
        data=portable(scope,args,opts,table_results)
    else:
        opts=_opts(args);form,window=F.form_and_window(S,c,args.get('key'));root=args.get('root_key')
        history=live_history(S,c,form,window,opts,root,saving=args);scope=Scope(S,history)
        keys=selected_keys(scope,args,opts);_,excluded,_=scope.ignore(args.get('ignore'));keys-=excluded
        table_results=[]
        if opts['include_tables']:
            observed,effects=live_tables(S,c,history,args.get('table_rules'),opts,keys)
            table_results=[(settings,rows) for settings,rows,complete in observed]
            final=live_history(S,c,form,window,opts,root,saving=args)
            if ({k:scope.path(k) for k in scope.elements}!={k:Scope(S,final).path(k) for k in final.elements} or
                    history.context.get('modified')!=final.context.get('modified') or history.context.get('pages')!=final.context.get('pages')):
                C.fail('baseline_state_unstable','The form changed during table observations.',table_effects=effects)
            scope=Scope(S,final)
        data=portable(scope,args,opts,table_results)
    payload=C.encoded(data)+b'\n'
    # Never publish an expected-state file which the same configuration
    # would refuse to load in the next run.
    validate_file(C.json_loads(payload,budget=S._snapshot_storage().memory_bytes))
    receipt=Files.publish_baseline(S,target,payload,args['overwrite'],deadline,previous=previous)
    return dict(ok=True,complete=True,schema_version=1,element_count=len(data['elements']),table_count=len(data['tables']),
        row_count=sum(len(t['rows']) for t in data['tables']),table_effects=effects,**receipt)


def _compare_form(scope,expected,d):
    o=expected['observation'];keys=set(scope.elements);found=set();excludes=set();ignored={}
    for rule in expected['ignore']:
        key=scope.resolve(rule['element'],required=False,portable=True,keys=keys)
        if key:
            if rule.get('subtree'):excludes.update(k for k in keys if k==key or k.startswith(key+'.'))
            else:ignored.setdefault(key,set()).update(rule['properties'])
    keys-=excludes
    if o['selection'] is not None:
        keys={k for s in o['selection'] if (k:=scope.resolve(s,required=False,portable=True,keys=keys))}
    coverage=scope.h.coverage=='verified'
    if not coverage:d.unavailable('structure_unavailable')
    for node in expected['elements']:
        C.check();sel=node['selector']
        omitted,saved_ignored=ignored_saved(sel,expected['ignore'])
        if omitted:continue
        key=scope.resolve(sel,required=False,portable=True,keys=keys)
        if key is None:
            if coverage:d.add('element_missing',sel,None)
            else:d.unavailable('element_unavailable',selector=sel)
            continue
        found.add(key);actual=scope.nodes[key]
        if actual.get('type')!=sel.get('type') or (o['structure_mode']=='equals' and scope.path(key)!=sel.get('path')):
            d.add('element_structure',sel,scope.canonical(key,strict=False))
        for prop,want in node['properties'].items():
            status=scope.h.status(key,prop);value=actual.get(prop)
            if prop in ignored.get(key,()) or prop in saved_ignored:continue
            if status!='read' or (type(value) is not bool if prop in N.FLAGS else type(value) is not str):
                d.unavailable('property_unavailable',selector=sel,property=prop);continue
            equal=M.match_text(want,value) if prop=='presentation' else want==value
            if equal is None:d.unavailable('property_comparison_unavailable',selector=sel,property=prop)
            elif not equal:d.add('field_value',want,value,name=sel['name'],property=prop)
    if o['structure_mode']=='equals':
        for key in sorted(keys-found):d.add('element_added',None,scope.canonical(key,strict=False))
    try:
        actual=state(scope,o['properties'],excludes)
        if expected['state'].get('modified')!=actual.get('modified'):d.add('modified',expected['state'].get('modified'),actual.get('modified'))
        if 'pages' in expected['state']:
            wanted={C.encoded(p['group']):p for p in expected['state']['pages']
                    if not ignored_saved(p['group'],expected['ignore'])[0]}
            now={C.encoded(p['group']):p for p in actual['pages']}
            for k in wanted.keys()|now.keys() if o['structure_mode']=='equals' else wanted.keys():
                if wanted.get(k)!=now.get(k):d.add('page',wanted.get(k),now.get(k))
    except C.Failure as exc:d.unavailable(exc.code)
    d.compared['elements']=len(found)
    return keys


def check_once(S,c,expected,args):
    form,window=F.form_and_window(S,c,args.get('key'));o=expected['observation']
    d=C.Differences(args['max_differences'],args['max_value_chars'])
    if expected['form'].get('form_identity')=='explicit' and args.get('key') is None:C.fail('form_required','This baseline requires an explicit form address.')
    if expected['form'].get('form_name') and form.get('form_name')!=expected['form']['form_name']:
        if not form.get('form_name'):d.unavailable('form_identity_unavailable')
        else:d.add('form',expected['form'].get('form_name'),form.get('form_name'))
        return d.result(),{},[]
    root=None
    if o['root'] is not None:
        structure=live_history(S,c,form,window,dict(properties=[],visible_only=False,include_commands=True),None)
        root=Scope(S,structure).resolve(o['root'],required=False,portable=True)
        if root is None:d.add('root',o['root'],None);return d.result(),{},[]
    history=live_history(S,c,form,window,o,root,expected=expected);scope=Scope(S,history)
    scope_keys=_compare_form(scope,expected,d);tables=[];effects=[]
    expected_tables=[t for t in expected['tables'] if not ignored_saved(t['selector'],expected['ignore'])[0]]
    if expected_tables:
        try:
            tables,effects=live_tables(S,c,history,None,dict(max_rows=10000),scope_keys,baseline=expected_tables)
            final=live_history(S,c,form,window,o,root,expected=expected)
            # Selection can run application handlers; compare the final
            # properties, not an earlier state captured before table reads.
            if (set(history.elements)!=set(final.elements) or history.context.get('modified')!=final.context.get('modified')
                    or history.context.get('pages')!=final.context.get('pages')):
                C.fail('baseline_state_unstable','The form changed during the table comparison.')
            d=C.Differences(args['max_differences'],args['max_value_chars'])
            scope=Scope(S,final);scope_keys=_compare_form(scope,expected,d)
        except (C.Failure,_checks.Failure,N.Failure,P.B.Failure,tc1c.OperationError) as exc:
            effects=getattr(exc,'details',{}).get('table_effects',effects)
            d.unavailable(getattr(exc,'code','row_coverage_unverified'),error=str(exc))
    for settings,rows,complete in tables:
        C.check();wanted=settings['rows'];keys=settings['row_key'];name=settings['selector']['name']
        if not verify_keys(rows,keys):d.add('row_key_duplicate',keys,None,table=name);continue
        outcome=M.set_result(wanted,rows,mode=settings['mode'],ordered=settings['ordered'],rows=True,complete=complete,budget=M.Budget(C.check))
        if outcome.matched is False:
            for diff in outcome.differences:d.add('table_rows',diff.get('expected'),diff.get('actual'),table=name,reason=diff.get('reason'),index=diff.get('index'))
        elif outcome.matched is None:d.unavailable('table_values_unavailable',table=name)
        elif not complete:d.partial=True
        d.compared['rows']=d.compared.get('rows',0)+len(rows)
    d.compared['tables']=len(tables)
    # Diagnostic observation contains only selected portable properties, not
    # a raw form dump or the transient runtime addresses.
    ignored={}
    for rule in expected['ignore']:
        key=scope.resolve(rule['element'],required=False,portable=True,keys=scope_keys)
        if key and 'properties' in rule:ignored.setdefault(key,set()).update(rule['properties'])
    actual=dict(elements=[dict(selector=scope.canonical(k,strict=False),properties=node_properties(scope,k,o['properties'],ignored.get(k,()),saving=False)[0])
                 for k in sorted(scope_keys) if k in scope.elements],
                tables=[dict(selector=t['selector'],rows=r,complete=full) for t,r,full in tables])
    return d.result(table_effects=effects),actual,effects


def check(S,c,args,expected,deadline):
    start=time.monotonic();end=start+args['timeout'];attempts=0;last=None;actual={}
    while True:
        try:
            C.check(deadline);attempts+=1
            result,actual,effects=check_once(S,c,expected,args)
        except C.Failure as exc:
            if last is None or exc.code!='reference_io_timeout':raise
            last.update(ok=False,code=exc.code,error=str(exc),io_timed_out=True)
            break
        last=result
        if result.get('matched') is True or result.get('matched') is None or result.get('complete') is False:break
        if args['timeout']==0:break
        if time.monotonic()>=end:result['code']='check_timeout';break
        if any(t.get('cleanup_error') or t.get('cursor_restored') is False for t in effects):break
        wake=min(end,time.monotonic()+args['interval'])
        try:
            while time.monotonic()<wake:C.check(deadline);time.sleep(min(.05,max(0,wake-time.monotonic())))
        except C.Failure as exc:
            if exc.code!='reference_io_timeout':raise
            last.update(ok=False,code=exc.code,error=str(exc),io_timed_out=True);break
        if time.monotonic()>=end:result['code']='check_timeout';break
    last.update(attempts=attempts,elapsed=round(time.monotonic()-start,4))
    return last,actual
