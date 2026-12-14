"""Verified operations on the quick user settings of an open report."""
from collections import Counter
from contextlib import contextmanager
from datetime import date, datetime
import math
import re
import time
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictStr, ValidationError, model_validator

import guids as G
import tc1c
import _check_observation as O
import _element_observation as E
import _field_batches as B
import _minor_ui as M
import _ui_operations as U
import _report_settings_layout as L
import _selection_proof as P
import _multi_value_selection as MV
import _value_selection as V
import _choice_scan as Scan
import _choice_search as Choice
import _list_filter_dates as Dates
import _list_settings_tree as Tree
import _selection_recording as Recording
from _list_ui import safe, unchanged_windows


ACTIONS = frozenset(('get_report_settings', 'set_report_settings'))
VALUE_KEYS = ('value','text','values','select','period')
OPTION_KEYS = (*VALUE_KEYS,'enabled','comparison')
STABLE_ERRORS = frozenset(('value_unavailable','unsupported_platform_version','check_state_unavailable',
    'unsupported_receiver','unsupported_element_type','object_state_unavailable','page_state_unavailable'))
UI_ONLY = frozenset(getattr(G,n) for n in (
    'ACTIVATE','GOTO_FIRST_ROW','GOTO_LAST_ROW','GOTO_NEXT_ROW','GOTO_PREVIOUS_ROW','GOTO_ROW',
    'GOTO_NEXT_ITEM','GOTO_PREVIOUS_ITEM','SELECT_ALL_ROWS','DESELECT_ALL_ROWS',
    'EXPAND_TABLE','COLLAPSE_TABLE','EXPAND_GROUP','COLLAPSE_GROUP','OPEN_DROP_LIST','CLOSE_DROP_LIST',
    'START_CHOOSING','OPEN_FIELD','CANCEL_EDIT','BEGIN_EDIT_CURRENT_AREA') if hasattr(G,n))
SELECTION_EFFECTS=frozenset(getattr(G,n) for n in (
    'CHOOSE_ROW','CHOOSE_FROM_DROP_LIST','EXECUTE_CHOICE_FROM_CHOICE_LIST','EXECUTE_CHOICE_FROM_LIST',
    'INPUT_TEXT','SET_CHECK','CLEAR') if hasattr(G,n))


class AbsolutePeriod(BaseModel):
    model_config = ConfigDict(extra='forbid')
    start: StrictStr
    end: StrictStr

    @model_validator(mode='after')
    def validate_dates(self):
        start,end=absolute_date(self.start),absolute_date(self.end)
        if start>end:
            raise ValueError('period.start must not be later than period.end.')
        return self


class PresetPeriod(BaseModel):
    model_config = ConfigDict(extra='forbid')
    preset: Annotated[StrictStr,Field(min_length=1)]


class EntryOptions(BaseModel):
    model_config = ConfigDict(extra='forbid')
    enabled: StrictBool | None = None
    comparison: StrictStr | None = None
    value: StrictStr | None = None
    text: StrictStr | None = None
    values: B.MultiValues | None = None
    select: B.SelectionOptions | None = None
    period: AbsolutePeriod | PresetPeriod | None = None

    @model_validator(mode='after')
    def valid_options(self):
        if any(k in self.model_fields_set and getattr(self,k) is None for k in OPTION_KEYS):
            raise ValueError('Omit an unused option instead of supplying null.')
        data=self.model_dump(exclude_none=True)
        if not set(data).intersection(OPTION_KEYS) or sum(k in data for k in VALUE_KEYS)>1:
            raise ValueError('Specify enabled/comparison or one of value, text, values, select, period.')
        if self.comparison == '':
            raise ValueError('comparison must be an exact nonempty choice.')
        if isinstance(self.select, B.Selection):
            if self.select.open_create_if_missing:
                raise ValueError('Report settings cannot create missing objects.')
            if self.select.match is not None and not self.select.expected:
                raise ValueError('match selection requires expected.')
        if self.values is not None:
            MV.options(self.values)
        return self


class NameEntry(EntryOptions):
    name: Annotated[StrictStr,Field(min_length=1)]


class RefEntry(EntryOptions):
    ref: Annotated[StrictStr,Field(min_length=1)]


class AddressEntry(EntryOptions):
    key: Annotated[StrictStr,Field(min_length=1)]
    handle: Annotated[StrictStr,Field(min_length=1)]


SettingsRef = Annotated[list[NameEntry | RefEntry],Field(min_length=1,max_length=B.LIMIT)]
SettingsAddress = Annotated[list[NameEntry | AddressEntry],Field(min_length=1,max_length=B.LIMIT)]


def absolute_date(value):
    if not isinstance(value,str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}',value):
        raise ValueError('Use YYYY-MM-DD for each absolute period boundary.')
    result=date.fromisoformat(value)
    if result==date.min:
        raise ValueError('The empty 1C date is not an absolute period boundary.')
    return result


def entries(items, mode='off'):
    if not isinstance(items,list) or not 1<=len(items)<=B.LIMIT:
        P.fail('invalid_report_settings','settings must be a list of 1 to 100 report setting objects.')
    result=[]
    for index,raw in enumerate(items):
        item=raw.model_dump(exclude_unset=True) if isinstance(raw,BaseModel) else raw
        if not isinstance(item,dict):
            P.fail('invalid_report_settings','Each settings entry must be an object.',index=index)
        selectors=set(item)&{'name','ref','key','handle'}
        cls=NameEntry if selectors=={'name'} else RefEntry if mode=='id' and selectors=={'ref'} else AddressEntry if mode!='id' and selectors=={'key','handle'} else None
        if cls is None:P.fail('invalid_report_settings','Use one exact name or the original setting control address.',index=index)
        try:
            result.append(cls.model_validate(item,strict=True).model_dump(exclude_none=True))
        except ValidationError as exc:
            messages=[]
            for error in exc.errors(include_input=False,include_context=False,include_url=False):
                path='.'.join(str(v) for v in error['loc'] if not str(v).startswith('function-after'))
                message=(path+': ' if path else '')+error['msg']
                if message not in messages:messages.append(message)
            P.fail('invalid_report_settings','Invalid settings entry: '+'; '.join(messages)[:1000],index=index)
        except (B.Failure,ValueError) as exc:
            P.fail('invalid_report_settings','Invalid settings entry: '+str(exc)[:500],index=index)
    return result


def refs(action, args):
    if action!='set_report_settings' or not isinstance(args.get('settings'),list):
        return []
    return [v['ref'] for x in args['settings'] if isinstance(v:=B.plain(x),dict) and isinstance(v.get('ref'),str)]


def resolve_arguments(S, args):
    mode=S._address_mode()
    items=entries(args.get('settings'),mode)
    registry=S._refs.for_client(S._need()) if mode=='id' else None
    for item in items:
        if 'ref' in item:
            key,handle=registry.resolve(item.pop('ref'))
            if not handle:
                P.fail('ref_unavailable','Find the setting again; its original handle is required.')
            E.witness_original(S,key,handle,registry._lineage.get(key,()))
            item.update(key=key,handle=handle)
        elif 'key' in item:
            S._response.check_ref_args(item)
    return {**args,'settings':items}


def public_error(action,args,mode='off'):
    if action not in ACTIONS:
        return None
    try:
        n=args.get('max_rows',500);t=args.get('timeout',180)
        if n is not None and (type(n) is not int or not 1<=n<=10000):
            P.fail('invalid_row_limit','max_rows must be an integer from 1 to 10000.')
        if t is not None and (type(t) not in (int,float) or not math.isfinite(t) or not 0<t<=3600):
            P.fail('invalid_timeout','timeout must be greater than 0 and at most 3600 seconds.')
        if args.get('include_details') is not None and type(args['include_details']) is not bool:
            P.fail('invalid_arguments','include_details must be boolean.')
        if action=='set_report_settings':
            entries(args.get('settings'),mode)
    except Exception as exc:
        return dict(ok=False,**B.error(exc))


def optional(read):
    try:
        return read()
    except tc1c.OperationError as exc:
        if exc.status not in (8,9,10,11,12,13,17):raise
    except Exception as exc:
        if getattr(exc,'code',None) not in STABLE_ERRORS:raise
    return None


def boolean(value):
    try:return B.checkbox_state(value)
    except B.Failure:return None


def same(a,b):
    return M.same(a,b)


def descriptor(obj):
    return P.address(obj) if obj else None


def one(objects,name,cls=None):
    found=[o for o in objects if o.get('name')==name and (cls is None or cls==o.get('class')) and o.get('handle')]
    if len(found)!=1:P.fail('report_settings_unavailable','The standard control is missing or ambiguous: '+name)
    return found[0]


def shape(setting,form,*,portable=False):
    def role_path(obj):
        path=Recording.relative(form['key'],obj['key'])
        if portable:
            # These numbers belong to the generated presentation, not to
            # the identity of a DCS user setting across report sessions.
            path=re.sub(r'(Элемент|Строка|Колонка|Период|ВыбратьПериод)\d+',r'\1#',path)
        return dict(path=path,cls=obj.get('class'),type=obj.get('type'))
    return dict(name=setting['name'],kind=setting['kind'],roles={k:role_path(o) for k,o in setting['controls'].items()})


def settings_command(report):
    """Identify the standard command before permitting even a read-only open."""
    expected=(('КомандыИПоказатели','UsualGroup'),('ОсновнаяКоманднаяПанель','CommandBar'),
              ('ГруппаНастройкиОтчета','ButtonGroup'),('ГруппаНастройкиИСохраненияВарианта','ButtonGroup'))
    hits=[]
    for obj in report.objects:
        if obj.get('name')!='ВсеНастройки' or obj.get('class')!='Button' or obj.get('type')!='CommandBarButton':
            continue
        parent=obj['key'].rsplit('.',1)[0]
        for name,kind in reversed(expected):
            group=report.nodes.get(parent)
            if not group or group.get('class')!='Group' or group.get('name')!=name or group.get('type')!=kind:
                break
            parent=parent.rsplit('.',1)[0]
        else:
            if parent==report.form['key'] and obj.get('handle'):hits.append(obj)
    if len(hits)!=1:P.fail('report_setting_comparison_unavailable','This report has no confirmed standard settings command.')
    return hits[0]


class Report:
    def __init__(self,S,c,scope,key,handle,max_rows,timeout):
        self.S,self.c,self.scope=S,c,scope
        self.max_rows,self.timeout=max_rows,timeout
        self.window=scope.active()
        forms=scope.forms_of(self.window)
        if len(forms)!=1 or forms[0]['key']!=key or forms[0].get('handle')!=handle:
            P.fail('inactive_form','Address the original active report form.')
        self.form=forms[0]
        self.pin=scope.pin_address(self.form)
        self.objects=[];self.settings=[];self.nodes={};self.stage='check_target'
        self.opened=None;self.ui_changed=False;self.changes_started=False
        self.setting_effects=0
        self.pending_settings=None
        self.refresh()

    def guard(self):
        self.scope.guard()
        if not same(self.scope.active(),self.window) or not any(
                same(o,self.form) and o.get('form_name')==self.form.get('form_name') and o.get('title')==self.form.get('title')
                for o in self.scope.forms_of(self.window)):
            P.fail('report_settings_changed','The original report form is not active.')

    def refresh(self):
        self.guard()
        self.objects=self.scope.structure(self.form['key'])
        self.nodes={self.form['key']:self.form,**{o['key']:o for o in self.objects}}
        try:self.settings=L.inventory(self.form,self.objects)
        except ValueError as exc:P.fail('report_settings_unavailable',str(exc))
        return self.settings

    def observation(self, form=None, nodes=None):
        obs=self.scope.observation();obs.form_obj=form or self.form
        obs.window=self.scope.active();obs.nodes=nodes or self.nodes
        return obs

    def obs(self):return self.observation()

    def flag(self,obj,guid):return self.observation().flag(obj,guid)

    def live(self,obj):
        actual=self.scope.lookup(obj['key'])
        if not same(obj,actual):P.fail('ref_unavailable','A report setting control was rebuilt. Discover it again.')
        return actual

    def call(self,action,obj,**kw):
        self.scope.guard()
        return P.call(self.S,action,obj,**kw)

    def clean(self):
        self.guard()
        P.ensure_selection_pending(self.S,self.c,self.form)
        B.ensure_pending(self.S,self.c,None);B.ensure_area_pending(self.S,self.c,self.form['key'])
        P.ensure_clean_form(self.S,self.c,self.form,spreadsheet=True,documents=True)

    def leave_list_focus(self,setting):
        # The clean, structurally read list has an empty edit buffer and a
        # possibly shortened DataPresentation. Leave it on a known ordinary
        # use control so a following independent call need not guess that
        # this is not the user's unfinished scalar input.
        current=self.S._input_current(self.c,self.form)
        obj=setting['controls'].get('use');val=setting['controls'].get('value')
        if obj and val and current==val['key']:
            self.require_writable(obj,setting)
            self.call('activate',obj);self.ui_changed=True

    def form_writable(self,obs,form):
        if not E.version(self.c) or E.version(self.c)<(8,3,25):
            return None
        enabled=optional(lambda:obs.flag(form,G.CURRENT_ENABLE))
        readonly=optional(lambda:obs.flag(form,G.CURRENT_READONLY))
        if enabled is False or readonly is True:return False
        return True if enabled is True and readonly is False else None

    def flags(self,obj,setting,obs,*,form=None,nodes=None):
        form=form or self.form;nodes=nodes or self.nodes
        controlling=setting['controls'].get('value') or setting['representative']
        path=[];key=obj['key']
        while key!=form['key']:
            node=nodes.get(key)
            if not node:return None,None
            path.append(node);key=self.S._collection_parent(key)
            if not key:return None,None
        visible=True;writable=self.form_writable(obs,form)
        for node in path:
            if node.get('type')=='Page':
                parent=nodes.get(self.S._collection_parent(node['key']))
                current=optional(lambda:obs.page(parent)) if parent and parent.get('type')=='Pages' else None
                if current is None:visible=None
                elif not same(current,node):return False,False
            flag=optional(lambda:obs.own_flag(node,'visible'))
            if flag is False:return False,False
            if flag is None:visible=None
            if node is not obj and (L.service_ancestor(obj,node,form,nodes) or L.service_ancestor(controlling,node,form,nodes)):continue
            for prop,blocked in (('enabled',False),('readonly',True)):
                if node.get('class') not in self.S._snapshots.FLAG_CLASSES[prop]:continue
                v=optional(lambda:obs.own_flag(node,prop))
                if v is blocked:writable=False
                elif v is None and writable is True:writable=None
        if visible is not True and writable is True:writable=None
        return visible,writable

    def require_writable(self,obj,setting):
        self.guard();self.live(obj)
        visible,writable=self.flags(obj,setting,self.observation())
        if visible is False:P.fail('target_hidden','The report setting control is not visible.')
        if writable is False:P.fail('target_disabled','The report setting control is not writable.')
        if visible is not True or writable is not True:
            P.fail('availability_unconfirmed','The report setting availability could not be confirmed.')

    def read_item(self,setting,obs=None):
        obs=obs or self.observation();ct=setting['controls'];use=ct.get('use');val=ct.get('value')
        visible,writable=self.flags(ct.get('period_button') or val or use,setting,obs)
        use_visibility,can_enable=self.flags(use,setting,obs) if use else (False,False)
        enabled=boolean(optional(lambda:obs.text(use))) if use and use_visibility is True else None
        item=dict(name=setting['name'],kind='period' if native_period_candidate(self,setting) else setting['kind'],enabled=enabled,value=None,
                  value_status='not_visible',comparison=None,comparison_status='not_read',
                  visible=visible,writable=writable,can_set_enabled=can_enable,
                  can_set_value=writable if val or ct.get('period_button') else False,
                  **descriptor(setting['representative']),details={k:descriptor(v) for k,v in ct.items()})
        if ct.get('period_button'):
            visibility=[self.flags(ct[k],setting,obs)[0] for k in ('period_start','period_end')]
            if all(v is True for v in visibility):
                a=optional(lambda:obs.text(ct['period_start'],'edit_text'));b=optional(lambda:obs.text(ct['period_end'],'edit_text'))
                item['details']['period']=dict(start=None,end=None,mode=None,preset=None,start_text=a,end_text=b)
                if isinstance(a,str) and isinstance(b,str):
                    item.update(value=a+' – '+b,value_status='read')
                else:item['value_status']='unavailable'
            else:item['value_status']='unavailable' if None in visibility else 'not_visible'
        elif val and visible is True:
            value=optional(lambda:obs.text(val))
            if value is None:value=optional(lambda:obs.text(val,'presentation'))
            item.update(value=value,value_status='read' if isinstance(value,str) else 'unavailable')
        elif val and visible is None:item['value_status']='unavailable'
        if ct.get('comparison'):
            comp_visible=self.flags(ct['comparison'],setting,obs)[0]
            if comp_visible is True:
                v=optional(lambda:obs.text(ct['comparison']))
                item.update(comparison=v,comparison_status='read' if isinstance(v,str) else 'unavailable')
            elif comp_visible is None:item['comparison_status']='unavailable'
        return item

    def select(self,entry):
        if 'name' in entry:
            matches=[s for s in self.settings if s['name']==entry['name']]
        else:
            matches=[s for s in self.settings if any(v['key']==entry.get('key') and v['handle']==entry.get('handle') for v in s['controls'].values())]
        if len(matches)!=1:
            P.fail('ambiguous_report_setting' if matches else 'report_setting_not_found','Use the exact name or a live control address of one report setting.',
                   candidates=[dict(name=s['name'],**descriptor(s['representative'])) for s in matches])
        return matches[0]

    def by_index(self,old,*,rebind=False):
        self.refresh()
        hits=[s for s in self.settings if s['index']==old['index'] and shape(s,self.form)==shape(old,self.form)]
        if len(hits)!=1:
            P.fail('report_settings_changed','The original generated report setting no longer exists.')
        if not rebind and any(not same(obj,hits[0]['controls'][role]) for role,obj in old['controls'].items()):
            P.fail('ref_unavailable','An original report setting control was replaced before this operation.')
        for o in hits[0]['controls'].values():
            self.scope.step_proofs[(o['key'],o['handle'])]=self.scope.revision(o['key'])
        return hits[0]

    @contextmanager
    def mutation(self):
        def sent(client,guid,key,kind):
            if client is self.c:
                self.ui_changed=True
                if guid not in UI_ONLY:
                    self.changes_started=True;self.setting_effects+=1
        with self.scope.observe_sends(sent):yield

    def selection(self,action,obj,options,*,frame=None):
        target=frame or self
        (target.owner_guard if frame is not None else target.guard)();self.live(obj)
        data_sent=False
        def observe(client,guid,key,kind):
            nonlocal data_sent
            if client is self.c:
                self.ui_changed=True
                if guid in SELECTION_EFFECTS:data_sent=True
        result=None
        try:
            with self.scope.observe_sends(observe):
                result=getattr(self.S,'tc_'+action)(**P.address(obj),**options)
            B.require_result(result)
            return result
        finally:
            if data_sent or isinstance(result,dict) and (result.get('selection_sent') or result.get('input_attempted') or
                    result.get('type_selection_sent')):
                self.changes_started=True;self.setting_effects+=1

    def restoration(self):
        """Describe the window left by an interrupted observation, without acting on it."""
        if safe(self.c):
            try:
                active=self.scope.active()
                if not same(active,self.window):
                    return dict(restored=False,window=active,restoration_error='The original report window is not active.')
                if self.opened is None:
                    self.guard()
                    return dict(restored=True)
            except Exception:
                pass
        if self.opened is not None:
            return dict(restored=False,window=self.opened.window,
                        restoration_error='An owned or unrecognized report editor was left without confirmed closure.')
        return dict(restored=False,restoration_error='The original report window could not be confirmed.')

    def interrupted_read(self,exc):
        out=dict(ok=False,complete=False,**B.error(exc),**self.restoration())
        if getattr(exc,'code',None)=='report_settings_restoration_failed':
            out.update(restored=False,restoration_error=str(exc))
        items=getattr(self,'partial_items',None)
        if items is not None:
            out['settings']=[{**{k:v for k,v in i.items() if k not in ('key','handle','details')},
                              'details':{k:v for k,v in i.get('details',{}).items() if k in ('period','values')}} for i in items]
            out['observed_before_failure']=True
        return out

    def change_use(self,setting,value):
        obj=setting['controls'].get('use')
        if not obj:P.fail('report_setting_use_unavailable','This setting has no use checkbox.')
        actual=boolean(self.observation().text(obj))
        if actual is None:P.fail('value_unavailable','The setting use flag is unknown.')
        if actual is not value:
            self.require_writable(obj,setting)
            with self.mutation():self.call('set_check',obj,checked=value)
            return True
        return False

    def details(self,setting,item):
        ct=setting['controls'];v=ct.get('value')
        deferred=getattr(self,'deferred_list_comparisons',{}).get(setting['index'])
        comparison=deferred[0] if deferred else item['comparison']
        if ct.get('period_button') or setting['kind']=='period' or native_period_candidate(self,setting):
            result=Period(self,setting).read()
            item.update(kind='period',details_status='read' if result['mode'] and result['start'] and result['end'] else 'unavailable')
            item['details']['period']=result
            if item['details_status']=='unavailable':
                item['details_error']='The accepted period boundaries or its mode could not be established.'
        elif comparison in LIST_COMPARISONS and v:
            source=MV.Source(self.S,self.c,self.scope,v['key'],v['handle'],dict(max_rows=self.max_rows))
            self.ui_changed=True
            source.prepare();values=source.read()
            self.leave_list_focus(setting)
            item.update(kind='list',details_status='read')
            item['details']['values']=values
            if deferred:
                if not shortened_list_matches(deferred[2],deferred[1],values):
                    item['comparison_error']='The separate source values do not confirm the linked filter.'
                else:
                    item.update(comparison=comparison,comparison_status='read')
                    item.pop('comparison_error',None)
        elif item.get('details_status') in ('read','not_applicable') or item.get('value_status')=='unavailable':
            item.setdefault('details_status','unavailable')
            return
        elif item['comparison'] in LIST_COMPARISONS:
            item.update(details_status='unavailable',details_error='The separate list values are not confirmed.')
        elif item['comparison_status']=='read' and item['comparison']:
            item['details_status']='not_applicable'
        else:item.update(details_status='unavailable',details_error='No confirmed standard period, list or comparison editor was identified.')

    def inspect(self,include_details):
        original=list(self.settings)
        obs=self.observation();items=[self.read_item(s,obs) for s in original]
        self.partial_items=items;self.deferred_list_comparisons={}
        def state(i):
            return (i['enabled'],i['value'],i['value_status'],i['comparison'],i['comparison_status'])
        initial=[state(i) for i in items]
        errors=[];complete=all(not (i['value_status']=='unavailable' or i['comparison_status']=='unavailable' or
            self.settings[n]['controls'].get('use') and i['enabled'] is None) for n,i in enumerate(items))
        if include_details:
            self.clean()
            hidden=[s for s,i in zip(self.settings,items) if i['comparison_status']=='not_read']
            if hidden:
                try:
                    with Advanced(self) as advanced:
                        for s,i in zip(self.settings,items):
                            if i['comparison_status']=='not_read':advanced.detail(s,i)
                except Exception as exc:
                    if not safe(self.c) or self.opened is not None:raise
                    errors.append(B.error(exc));complete=False
                    for i in items:
                        if i['comparison_status']=='not_read':i['comparison_status']='unavailable'
            for n,(s,i) in enumerate(zip(original,items)):
                try:self.details(self.by_index(s),i)
                except Exception as exc:
                    if not safe(self.c) or self.opened is not None:raise
                    i['details_status']='unavailable';errors.append(dict(name=i['name'],**B.error(exc)))
                complete &= (i.get('details_status') in ('read','not_applicable') and
                             i['comparison_status']!='unavailable' and i['value_status']!='unavailable')
        # Publish only controls of the still-live original form.
        self.refresh()
        if [shape(s,self.form) for s in self.settings]!=[shape(s,self.form) for s in original]:
            P.fail('report_settings_changed','The report settings changed during reading.')
        if any(not same(old['controls'][k],new['controls'][k])
                for old,new in zip(original,self.settings) for k in old['controls']):
            P.fail('report_settings_changed','A quick setting control was replaced during reading.')
        if include_details:
            observed=[self.read_item(s,self.observation()) for s in self.settings]
            if initial!=[state(i) for i in observed]:
                P.fail('report_settings_restoration_failed','The quick settings changed while reading their details.')
            for item,current in zip(items,observed):
                item.update({k:current[k] for k in ('visible','writable','can_set_enabled','can_set_value')})
        for i,s in zip(items,self.settings):
            i.update(descriptor(s['representative']))
            i['details'].update({k:descriptor(v) for k,v in s['controls'].items()})
        result=dict(ok=True,complete=bool(complete),form=self.form,settings=items,errors=errors)
        if include_details:result.update(restored=True,ui_changed=self.ui_changed)
        return result


class Dialog:
    """A freshly opened dialog, bound to the report and all pre-existing roots."""
    def __init__(self,report,action,obj,allowed,*,parent=None,navigation_guard=None):
        self.report=self.ui=report;self.S,self.c,self.scope=report.S,report.c,report.scope
        self.parent=parent
        if parent is None:
            report.guard();report.clean()
        else:
            parent.owner_guard()
            P.ensure_selection_pending(self.S,self.c,parent.form)
            B.ensure_pending(self.S,self.c,None);B.ensure_area_pending(self.S,self.c,parent.form['key'])
            if navigation_guard is None:
                P.ensure_clean_form(self.S,self.c,parent.form,spreadsheet=True,documents=True)
            else:navigation_guard()
        report.live(obj)
        self.before=self.scope.roots()
        if report.window['key'] not in self.before:P.fail('window_state_unavailable','The report window is missing.')
        if navigation_guard is None:
            (parent or report).call(action,obj)
        else:
            with self.scope.final_guard(G.CLICK,obj,navigation_guard,verified_receiver=True):
                (parent or report).call(action,obj)
        report.ui_changed=True
        self.window=self.scope.active();roots=self.scope.roots()
        if self.window['key'] in self.before or not unchanged_windows(self.before,roots,opened=(self.window['key'],)):
            P.fail('report_settings_dialog_unavailable','The expected owned report editor did not open.')
        # Remember the new window separately from the right to interact with
        # its form. An unknown editor remains untouched and is reported.
        report.opened=self
        forms=self.scope.forms_of(self.window)
        if len(forms)!=1 or forms[0].get('class')!='ManagedForm':
            P.fail('report_settings_dialog_unavailable','The opened editor is not a unique managed form.')
        self.form=forms[0]
        if not allowed(self.form):
            P.fail('report_settings_dialog_unavailable','An unrecognized editor opened; no further action was sent.')
        self.refresh()

    def guard(self):
        self.scope.guard()
        if not same(self.scope.active(),self.window):P.fail('report_settings_changed','The owned editor is no longer active.')
        forms=self.scope.forms_of(self.window)
        if (len(forms)!=1 or not same(forms[0],self.form) or
                any(forms[0].get(k)!=self.form.get(k) for k in ('form_name','title'))):
            P.fail('report_settings_changed','The owned editor changed.')

    def owner_guard(self):
        self.guard()
        roots=self.scope.roots()
        if not unchanged_windows(self.before,roots,opened=(self.window['key'],)) or not any(
                same(o,self.report.form) and o.get('form_name')==self.report.form.get('form_name') and o.get('title')==self.report.form.get('title')
                for o in self.scope.forms_of(self.report.window)):
            P.fail('report_settings_changed','The owner or original window set changed while the report editor was open.')
        if self.parent is not None and not any(same(f,self.parent.form) for f in self.scope.forms_of(self.parent.window)):
            P.fail('report_settings_changed','The original parent report editor changed.')

    def refresh(self):
        self.guard();self.objects=self.scope.structure(self.form['key'])
        for obj in (self.window,self.form,*self.objects):
            if obj.get('handle'):
                self.scope.step_proofs[(obj['key'],obj['handle'])]=self.scope.revision(obj['key'])
        return self

    def one(self,name,cls=None):return one(self.objects,name,cls)

    def call(self,action,obj,**kw):
        self.owner_guard();self.report.live(obj);return self.report.call(action,obj,**kw)

    def obs(self):
        self.guard();return self.report.observation(self.form,{self.form['key']:self.form,**{o['key']:o for o in self.objects}})

    def text(self,obj,prop='text'):return self.obs().text(obj,prop)

    def flag(self,obj,guid):return self.obs().flag(obj,guid)

    def closed(self):
        roots=self.scope.roots()
        target=self.parent.window if self.parent is not None else self.report.window
        if not unchanged_windows(self.before,roots) or not same(self.scope.active(),target):
            P.fail('report_settings_restoration_failed','The original report window was not restored.')
        self.report.opened=self.parent
        (self.parent or self.report).refresh()

    def close(self,button):
        self.refresh();obj=self.one(button,'Button')
        if not self.flag(obj,G.CURRENT_VISIBLE) or not self.flag(obj,G.CURRENT_ENABLE):
            P.fail('report_settings_restoration_failed','The owned editor command is not available.')
        def verify():
            self.owner_guard();self.report.live(obj)
            if not same(self.one(button,'Button'),obj) or not self.flag(obj,G.CURRENT_VISIBLE) or not self.flag(obj,G.CURRENT_ENABLE):
                P.fail('report_settings_changed','The owned editor confirmation changed.')
        with self.scope.final_guard(G.CLICK,obj,verify,verified_receiver=True):
            self.call('click',obj)
        self.closed()


def native_period_stamp(report,setting):
    val=setting['controls'].get('value')
    if not val:return None
    lineage=[]
    for role,obj in sorted(setting['controls'].items()):
        key=obj['key'];chain=[]
        while key!=report.form['key']:
            node=report.nodes.get(key)
            if not node or not node.get('handle'):return None
            chain.append(tuple(node.get(k) for k in ('key','handle','name','class','type','title')))
            key=key.rsplit('.',1)[0]
            if not key.startswith(report.form['key']):return None
        lineage.append((role,tuple(chain)))
    return (getattr(report.c,'_transport_epoch',None),report.form['key'],report.form['handle'],
            report.form.get('form_name'),report.form.get('title'),setting['name'],tuple(lineage),val['key'],val['handle'])


def native_period_candidate(report,setting):
    stamp=native_period_stamp(report,setting)
    return stamp is not None and stamp in getattr(report.c,'_report_period_witnesses',())


def date_witness(begin,end):
    """Intersect observed date-mask orders; end-of-day is not midnight."""
    candidates=[]
    for sep in ('.','/'):
        for month_first in ((False,) if sep=='.' else (True,False)):
            mask=Dates.Mask(sep,month_first,'date');values=[]
            try:
                for (buf,presentation),clock in ((begin,(0,0,0)),(end,(23,59,59))):
                    d=mask.parse(buf)
                    if d.date()==date.min:raise ValueError('empty date')
                    # Native slash presentations can include a clock even
                    # when the edit mask contains dates only.
                    try:display,has_time=mask.displayed_parts(presentation)
                    except ValueError:
                        for time_kind in ('24h','12h'):
                            try:display=Dates.Mask(sep,month_first,time_kind).parse(presentation);has_time=True;break
                            except ValueError:continue
                        else:raise
                    if d.date()!=display.date() or has_time and (display.hour,display.minute,display.second)!=clock:
                        raise ValueError('date and presentation disagree')
                    values.append(d.date())
                if values[0]>values[1]:continue
                candidates.append((mask,*values))
            except (ValueError,TypeError):continue
    return candidates[0] if len(candidates)==1 else None


class Period:
    def __init__(self,report,setting):
        self.report,self.setting=report,setting
        self.preset_plan=None

    def open(self):
        r=self.report;s=r.by_index(self.setting);ct=s['controls'];obj=ct.get('period_button') or ct.get('value')
        if not obj:P.fail('report_setting_value_unavailable','The setting has no period editor.')
        r.require_writable(obj,s)
        dialog=Dialog(r,'click' if ct.get('period_button') else 'start_choosing',obj,lambda f:f.get('form_name')=='Period')
        # Do not retain a type witness for a window with only a matching name.
        for name,cls in (('DateBegin','EditField'),('DateEnd','EditField'),('PeriodVariantTable','Table'),
                         ('PeriodVariantTableValue','EditField'),('GroupStandardPeriod','Group'),
                         ('SwitchText',None),('Select','Button'),('FormCancel','Button')):
            dialog.one(name,cls)
        stamp=native_period_stamp(r,s)
        if stamp is not None and not ct.get('period_button'):
            # Retain only proven descriptors of still-open report windows.
            roots=r.scope.roots()
            witnesses={w for w in getattr(r.c,'_report_period_witnesses',()) if w[0]==stamp[0] and
                       any(w[1].startswith(k+'.') for k in roots) and not (w[1]==stamp[1] and w[-2]==stamp[-2])}
            witnesses.add(stamp);r.c._report_period_witnesses=witnesses
        return dialog

    def state(self,d):
        sw=d.text(d.one('SwitchText'));standard=d.flag(d.one('GroupStandardPeriod','Group'),G.CURRENT_VISIBLE)
        mode=('preset' if standard and sw in ('Показать произвольный период','Show custom period') else
              'absolute' if not standard and sw in ('Показать стандартные периоды','Show standard periods') else None)
        preset=None
        if mode=='preset':
            preset=P.current_cell(d.S,d.c,d.one('PeriodVariantTable','Table'),'PeriodVariantTableValue',raw_value=True,exact_receiver=True)
            if not preset:mode=None
        values=[]
        for name in ('DateBegin','DateEnd'):
            o=d.one(name,'EditField');values.append((d.text(o,'edit_text'),d.text(o,'presentation')))
        witness=date_witness(*values)
        return dict(start=witness[1].isoformat() if witness else None,end=witness[2].isoformat() if witness else None,
                    mode=mode,preset=preset,start_text=values[0][0],end_text=values[1][0]),witness

    def read(self):
        d=self.open()
        try:result,_=self.state(d)
        finally:
            if safe(d.c):d.close('FormCancel')
        return result

    def standard(self,d,value):
        if not d.flag(d.one('GroupStandardPeriod','Group'),G.CURRENT_VISIBLE):d.call('click',d.one('SwitchText'));d.refresh()
        categories=('DayVariant','WeekVaraint','DecadeVariant','MonthPeriod','QuarterVariant','HalfYearVaraint','YearVariant','OtherVariant')
        visible=tuple(category for category in categories if any(o.get('name')==category and o.get('class')=='Button' for o in d.objects))
        def read_category(category):
            d.call('click',d.one(category,'Button'));d.refresh();table=d.one('PeriodVariantTable','Table')
            view=PeriodView(d,table,{'value':d.one('PeriodVariantTableValue','EditField')},limit=self.report.max_rows)
            return view,view.read()
        if self.preset_plan is not None and self.preset_plan[0]==value:
            _,old_categories,category,index,old_rows=self.preset_plan
            if visible!=old_categories:P.fail('report_settings_changed','The period category surface changed.')
            view,evidence=read_category(category)
            if [r.raw for r in evidence]!=old_rows:P.fail('report_settings_changed','The standard period list changed.')
            view.position(evidence,index)
            if P.current_cell(d.S,d.c,view.table,'PeriodVariantTableValue',exact_receiver=True)!=value:
                P.fail('report_period_unavailable','The requested standard period did not become current.')
            return
        found=[]
        for category in visible:
            view,evidence=read_category(category)
            matches=[i for i,row in enumerate(evidence) if row.values['value']==value]
            found.extend((category,i,[r.raw for r in evidence]) for i in matches)
        if len(found)!=1:P.fail('report_period_unavailable','The exact standard period is missing or ambiguous.',preset=value)
        category,i,old_rows=found[0]
        view,evidence=read_category(category);table=view.table
        if [r.raw for r in evidence]!=old_rows:P.fail('report_settings_changed','The standard period list changed.')
        if i>=len(evidence) or evidence[i].values['value']!=value:P.fail('report_settings_changed','The standard period list changed.')
        view.position(evidence,i)
        if P.current_cell(d.S,d.c,table,'PeriodVariantTableValue',exact_receiver=True)!=value:
            P.fail('report_period_unavailable','The requested standard period did not become current.')
        self.preset_plan=(value,visible,category,i,old_rows)

    def prepare(self,requested):
        d=self.open()
        try:
            before,witness=self.state(d)
            if 'preset' in requested and not (before['mode']=='preset' and before['preset']==requested['preset'] and witness):
                self.standard(d,requested['preset'])
                after,actual=self.state(d)
                if not actual or after['mode']!='preset' or after['preset']!=requested['preset']:
                    P.fail('report_period_unavailable','The draft standard period could not be established.')
            return before
        finally:
            if safe(d.c):d.close('FormCancel')

    def set(self,requested):
        r=self.report;d=self.open()
        try:
            before,witness=self.state(d)
            wanted_mode='preset' if 'preset' in requested else 'absolute'
            if before['mode']==wanted_mode and before['start'] and before['end'] and all(before.get(k)==v for k,v in requested.items()):
                d.close('FormCancel');return before
            if wanted_mode=='preset':self.standard(d,requested['preset'])
            else:
                if witness is None:
                    # A native month preset supplies an unambiguous draft
                    # sample; it is not applied to the report.
                    self.standard(d,'Этот месяц' if d.text(d.one('SwitchText')).startswith('Показать') else 'This month')
                    _,witness=self.state(d)
                if witness is None:P.fail('report_period_unavailable','The client date mask cannot be established.')
                mask=witness[0];start,end=(absolute_date(requested[k]) for k in ('start','end'))
                if d.flag(d.one('GroupStandardPeriod','Group'),G.CURRENT_VISIBLE):d.call('click',d.one('SwitchText'));d.refresh()
                order=[('DateBegin',start),('DateEnd',end)]
                if start>witness[2]:order.reverse()
                for name,value in order:
                    o=d.one(name,'EditField');d.call('input_text',o,text=mask.format(datetime.combine(value,datetime.min.time())))
                actual,_=self.state(d)
                if actual['mode']!='absolute' or any(actual[k]!=requested[k] for k in ('start','end')):
                    P.fail('value_not_confirmed','The draft period did not accept the requested absolute interval.')
            with r.mutation():d.close('Select')
        except Exception:
            if r.opened is d and safe(r.c):
                try:d.close('FormCancel')
                except Exception:pass
            raise
        self.setting=r.by_index(self.setting,rebind=True)
        actual=self.read()
        if not actual['start'] or not actual['end'] or actual['mode']!=wanted_mode or any(actual.get(k)!=v for k,v in requested.items()):
            P.fail('value_not_confirmed','The accepted period or its mode differs from the request.',actual_period=actual)
        return actual


class ReportTree(Tree.View):
    """Only walk backwards from the native end of an editable report table."""
    def surface(self):
        return [self.table,*self.columns.values(),*(o for group in getattr(self,'alternatives',{}).values() for o in group)]

    def verify_revisions(self):
        if any(self.frame.scope.revision(key)!=revision for key,revision in self.surface_revisions.items()):
            P.fail('report_settings_changed','The original settings table or its columns were replaced.')

    def prepare(self):
        super().prepare()
        if not hasattr(self,'surface_revisions'):
            self.surface_revisions={o['key']:self.frame.scope.pin_address(o).revision for o in self.surface()}
        else:self.verify_revisions()

    def move(self,action,**kw):
        # Revalidate the complete original table/column surface in one
        # recursive read instead of repeatedly resolving each ancestor.
        direct={'goto_first_row':G.GOTO_FIRST_ROW,'goto_last_row':G.GOTO_LAST_ROW,
                'goto_previous_row':G.GOTO_PREVIOUS_ROW}
        if self.frame.form.get('form_name')=='Period' and self.table.get('name')=='PeriodVariantTable':
            direct['goto_next_row']=G.GOTO_NEXT_ROW  # immutable native period choices, not editable report rows
        toggle=kw.get('toggle_selection',False)
        if action in direct:
            guid,middle,pad,kinds=direct[action],b'\xe2' if toggle else self.S.RS,None,('read',)
        elif action=='select_all_rows':
            guid,middle,pad,kinds=G.SELECT_ALL_ROWS,b'',None,('action','commit')
        elif action=='goto_row':
            fields=kw.get('fields') or {}
            guid,middle,pad,kinds=(G.GOTO_ROW,tc1c.mk_gotorow(fields=list(fields.items()),toggle_selection=toggle),
                                     tc1c.GOTOROW_PAD if fields else None,('read',))
        elif action in ('expand','collapse','go_one_level_up','go_one_level_down'):
            guid={'expand':G.EXPAND_TABLE,'collapse':G.COLLAPSE_TABLE,'go_one_level_up':G.GO_ONE_LEVEL_UP,
                  'go_one_level_down':G.GO_ONE_LEVEL_DOWN}[action]
            base=(b'\xe2\xcb\x55' if kw.get('subordinates') else b'\xe1\xcb\x55') if action=='expand' else self.S.RC
            middle,pad,kinds=tc1c.mk_tree_middle(base),tc1c.tree_row_pad(None),('action','commit')
        else:
            P.fail('invalid_arguments','An editable report table only supports bounded reverse navigation.')
        if not self.S._guid_available(self.c,guid):P.fail('unsupported_platform_version','The native settings navigation is unavailable.')
        scope=self.frame.scope
        def verify():
            self.frame.owner_guard();self.guard()
            nodes={o['key']:o for o in scope.structure(self.frame.form['key'])}
            nodes[self.frame.form['key']]=self.frame.form
            self.verify_revisions()
            if any(not same(nodes.get(o['key']),o) for o in self.surface()):
                P.fail('report_settings_changed','The original settings table or its columns changed.')
            problem=self.S._table_page_error(self.c,self.table['key'],strict=True,objects=nodes)
            if problem:B.require_result(problem)
        self._after_move=False
        self.S._code_execution.guard(self.c,guid,self.table['key'])
        if scope.probing:verify()
        with scope.final_guard(guid,self.table,verify,verified_receiver=True):
            for kind in kinds:
                reply=self.c.send_cmd(guid,**P.address(self.table),kind=kind,middle=middle,pad=pad)
                B.require_result(reply)
        self._after_move=True
        if action=='goto_row' and kw.get('fields'):
            O.body(reply['raw'],guid,self.table['key'])
            return tc1c.decode_goto_row(reply['raw'])

    def current(self,raw,*,expanded=True):
        row=super().current(raw,expanded=False)
        return Tree.Row(row.raw,row.values,tree_flag(self,G.EXPANDED) if expanded and self.tree else None)

    @staticmethod
    def same_row(a,b):
        # The raw selected row and branch state establish its position.
        # Grouped aliases can expose different empty/null presentations
        # after column activation; the target's actual role is checked
        # independently when it is about to be used.
        return a.raw==b.raw and a.expanded==b.expanded

    def isolated(self):
        # Moving to a boundary may retain the preceding selection. First
        # prove an existing current row, then explicitly isolate that row.
        if not any(self.cell(col) is not None for col in self.columns.values()):
            P.fail('report_setting_comparison_unavailable','No existing settings row could be confirmed.')
        self.move('goto_row');selected=self.selected()
        if len(selected)!=1:P.fail('report_setting_comparison_unavailable','The current settings row is not isolated.')
        return self.current(selected[0])

    def root_without_children(self,row):
        if self.selected()!=[row.raw] or self.current(row.raw)!=row:return False
        if not tree_flag(self,G.CAN_BE_EXPANDED):return True
        try:self.move('go_one_level_down')
        except tc1c.OperationError as exc:
            if exc.status!=12:raise
        else:return False
        return self.selected()==[row.raw] and self.current(row.raw)==row

    def single_complete(self,rows):
        return False

    def read(self):
        self.prepare();self.prefix=[];self.complete=False
        first=self.first(allow_empty=True)
        if first is None:
            self.move('goto_last_row')
            if not self.empty_probe():P.fail('report_settings_changed','The empty settings table changed.')
            return self.finish_rows()
        self.clear_current(first);self.move('goto_previous_row')
        left=self.selected()
        if self.current(first.raw)!=first:P.fail('report_settings_changed','The left settings boundary changed.')
        if not left:self.mode='single'
        elif left==[first.raw]:self.mode='multiple'
        else:P.fail('report_setting_comparison_unavailable','The settings selection mode is unknown.')
        self.move('goto_last_row');current=self.isolated()
        rows=[current]
        while True:
            if self.mode=='single':
                self.clear_current(current);self.move('goto_previous_row')
                selected=self.selected()
                if not selected:
                    if self.current(current.raw)!=current:P.fail('report_settings_changed','The left settings boundary changed.')
                    break
                if len(selected)!=1:P.fail('report_settings_changed','The settings selection mode changed.')
                current=self.current(selected[0])
            else:
                self.move('goto_previous_row',toggle_selection=True);selected=self.selected()
                if selected==[current.raw]:
                    if self.current(current.raw)!=current:P.fail('report_settings_changed','The left settings boundary changed.')
                    break
                prior=P.multiset([current.raw]);actual=P.multiset(selected)
                delta=actual-prior
                if prior-actual or len(selected)!=2 or sum(delta.values())!=1:
                    P.fail('report_setting_comparison_unavailable','The adjacent settings range did not extend by one row.')
                current=self.current(dict(next(iter(delta))))
                self.move('goto_row')
                if self.selected()!=[current.raw]:P.fail('report_settings_changed','The previous settings row is not isolated.')
            rows.append(current)
            if len(rows)>self.limit:self.limit_failure()
        self.prefix=list(reversed(rows))
        if self.prefix[0]!=first or self.first()!=first:
            P.fail('report_settings_changed','The backwards settings scan does not cover its first row.')
        if self.mode!='multiple' and self.single_complete(self.prefix):
            return self.finish_rows()
        # A successful GOTO_LAST_ROW alone is not proof of the end. Obtain
        # the independent complete selection from the same visible tree;
        # do not use GOTO_NEXT_ROW at its editable last row.
        self.move('select_all_rows')
        selected=self.selected()
        if P.multiset(selected)!=Tree.counts(self.prefix) or self.mode!='multiple' and len(selected)<=1:
            P.fail('report_setting_comparison_unavailable','The backward settings range and complete selection disagree.',
                   table=self.table.get('name'),selection_mode=self.mode,observed_count=len(self.prefix),
                   selected_count=len(selected))
        if self.first()!=first:P.fail('report_settings_changed','The settings range changed after its complete selection.')
        return self.finish_rows()

    def position(self,rows,index,*,reverse=True):
        if not 0<=index<len(rows):P.fail('report_settings_changed','The requested settings row is outside the observed range.')
        self.prepare()
        # Tree navigation from an arbitrary descendant may end at the
        # boundary of that branch. Use the same witnessed start as read().
        if not self.same_row(self.first(),rows[0]):P.fail('report_settings_changed','The first settings row changed.')
        self.move('goto_last_row')
        actual=self.isolated()
        if not self.same_row(actual,rows[-1]):
            P.fail('report_settings_changed','The last settings row changed.',expected=rows[-1].raw,actual=actual.raw)
        for i in range(len(rows)-2,index-1,-1):
            if self.mode=='single':
                self.clear_current(rows[i+1]);self.move('goto_previous_row')
                if self.selected()!=[rows[i].raw]:P.fail('report_settings_changed','The previous settings row changed.')
            else:
                self.move('goto_previous_row',toggle_selection=True)
                if (P.multiset(self.selected())!=Tree.counts(rows[i:i+2]) or
                        not self.same_row(self.current(rows[i].raw),rows[i])):
                    P.fail('report_settings_changed','The confirmed reverse settings range changed.')
                self.move('goto_row')
                if self.selected()!=[rows[i].raw]:P.fail('report_settings_changed','The previous settings row is not isolated.')
        if self.selected()!=[rows[index].raw] or not self.same_row(self.current(rows[index].raw),rows[index]):
            P.fail('report_settings_changed','The expected settings row is not current.')
        self.guard();return rows[index]


class PeriodView(ReportTree):
    """The native fixed period-choice list has no row-creation action."""
    read=Tree.View.read
    position=Tree.View.position


class FilterView(ReportTree):
    """BSP's mixed parameter/filter tree has several columns with one title."""
    def __init__(self,frame):
        table=frame.one('Отборы','Table')
        roles={'name':'ОтборыПредставлениеПользовательскойНастройки','use':'ОтборыИспользование',
               'field':'ОтборыПоле','comparison':'ОтборыВидСравнения','value':'ОтборыПравоеЗначение'}
        cols={k:frame.one(v,'EditField') for k,v in roles.items()}
        super().__init__(frame,table,cols,tree=True,empty=True,limit=frame.report.max_rows)
        self.alternatives={'field':[cols['field'],frame.one('ОтборыПараметр','EditField'),frame.one('ОтборыТипГруппы','EditField')],
                           'value':[cols['value'],frame.one('ОтборыЗначение','EditField')]}

    def empty_probe(self):
        # The ordinary tree reader uses the enabled/field role names for
        # its positive empty proof. No collection read on an empty table.
        columns=self.columns
        self.columns={'enabled':columns['use'],'field':columns['field']}
        try:return super().empty_probe()
        finally:self.columns=columns

    def single_complete(self,rows):
        # A nested settings editor has just the standard Filters section
        # (data parameters are defined on the report itself). A single
        # synthetic root with a proven absent child range is exhaustive.
        d=self.frame
        if (len(rows)!=1 or d.parent is None or not (d.form.get('title') or '').startswith('Настройка группировки "')
                or d.form.get('form_name')!=d.parent.form.get('form_name')):return False
        if (d.flag(d.one('РасширенныйРежим'),G.CURRENT_VISIBLE) is not False or
                d.one('Закрыть','Button').get('title')!='Отмена' or
                d.one('ЗакрытьИСформировать','Button').get('title')!='Завершить редактирование' or
                d.one('СтраницаОтборы','Group').get('title')!='Фильтры'):
            return False
        v=rows[0].values
        return (v['name']=='' and v['use']==v['field']=='Отборы' and v['comparison']==v['value']=='' and
                v['right_value'] is None and v['parameter_value'] is None and self.root_without_children(rows[0]))

    def current(self,raw,*,expanded=True):
        values=self.values(raw)
        for name,col in self.columns.items():
            candidates=self.alternatives.get(name,[col])
            actual=[]
            for candidate in candidates:
                try:actual.append(self.cell(candidate))
                except tc1c.OperationError as exc:
                    if exc.status not in (8,10,11,12,13,17):raise
                    actual.append(None)
            expected=values[name]
            if expected not in actual and not (expected=='' and None in actual):
                P.fail('report_setting_comparison_unavailable','An exact filter cell does not agree with its selected row.',
                       column=name,expected=expected,actual=actual)
            if name=='field':values['field_roles']=[o['name'] for o,v in zip(candidates,actual) if v==expected and expected]
            if name=='value':
                values['right_value'],values['parameter_value']=actual
        flag=None
        if expanded:
            r=self.c.send_cmd(G.EXPANDED,**P.address(self.table),kind='read',middle=tc1c.mk_tree_middle(b'\xe1\xcb\x55'),pad=tc1c.tree_row_pad(None))
            B.require_result(r);O.body(r['raw'],G.EXPANDED,self.table['key']);flag=tc1c.decode_expanded(r['raw'])
            if type(flag) is not bool:P.fail('report_setting_comparison_unavailable','The filter tree expansion state is unknown.')
        return Tree.Row(dict(raw),values,flag)

    def full(self):
        return full_tree(self,leaf=lambda row:bool(row.values['comparison']))

    def position(self,rows,index,*,reverse=True):
        if not 0<=index<len(rows):P.fail('report_settings_changed','The requested filter row is outside the observed range.')
        row=rows[index]
        witness=P.distinctive([r.raw for r in rows],row.raw,
                              ('Заголовок','Поле'),literal=True)
        if witness:
            self.prepare()
            if not self.same_row(self.first(),rows[0]):P.fail('report_settings_changed','The first filter row changed.')
            try:found=self.move('goto_row',fields=witness)
            except tc1c.OperationError as exc:
                if exc.status not in (8,10,11,12,13,17) or not safe(self.c):raise
                self.frame.owner_guard();found=False
            if found is True:
                actual=self.isolated()
                if not self.same_row(actual,row):
                    P.fail('report_settings_changed','The positioned filter row does not agree with the complete inventory.')
                self.guard();return actual
        return super().position(rows,index,reverse=reverse)

    def prove_role(self,rows,index,technical):
        """A visual group can echo one cell for all of its named members."""
        row=rows[index]
        hits=[o for o in self.alternatives['field']+self.alternatives['value'] if o.get('name')==technical]
        if len(hits)!=1:return False
        self.position(rows,index);column=hits[0];d=self.frame
        d.call('activate',column)
        self.guard()
        current=P.call(self.S,'get_current_item',self.table).get('item',[])
        if len(current)!=1 or not same(current[0],column):return False
        if self.selected()!=[row.raw]:return False
        actual=self.current(row.raw)
        value_role='parameter_value' if technical=='ОтборыЗначение' else 'right_value' if technical in ('ОтборыПоле','ОтборыПравоеЗначение') else None
        return self.same_row(actual,row) and (value_role is None or actual.values.get(value_role)==row.values.get(value_role))


def tree_flag(view,guid):
    r=view.c.send_cmd(guid,**P.address(view.table),kind='read',
                     middle=tc1c.mk_tree_middle(b'\xe1\xcb\x55'),pad=tc1c.tree_row_pad(None))
    B.require_result(r)
    O.body(r['raw'],guid,view.table['key'])
    result=tc1c.decode_expanded(r['raw'])
    if type(result) is not bool:P.fail('row_scan_incomplete','The original tree branch cannot be classified.')
    return result


def full_tree(view,leaf=lambda row:False,rows=None):
    rows=view.read() if rows is None else rows
    i=0
    # Expand every positively expandable collapsed branch in an owned
    # editor. Ordinals are only used with the verified complete range.
    while i<len(rows):
        row=rows[i]
        if row.expanded is False and not leaf(row):
            view.position(rows,i)
            if tree_flag(view,G.CAN_BE_EXPANDED):
                view.move('expand',subordinates=True);after=view.read();added=len(after)-len(rows)
                if (added<0 or Tree.stamp(rows[:i])!=Tree.stamp(after[:i]) or rows[i].raw!=after[i].raw or
                        Tree.stamp(rows[i+1:])!=Tree.stamp(after[i+1+added:]) or added and after[i].expanded is not True):
                    P.fail('report_settings_changed','The tree did not expand its original branch.')
                if not added and after[i].expanded is False:
                    view.position(after,i)
                    # Some standard tables return CAN_BE_EXPANDED=true
                    # even for a leaf. Require an independent native
                    # child-navigation refusal, not an ACK with no delta.
                    try:view.move('go_one_level_down')
                    except tc1c.OperationError as exc:
                        if exc.status!=12:raise
                    else:P.fail('row_scan_incomplete','The collapsed branch did not prove absence of children.')
                    if view.selected()!=[after[i].raw] or view.current(after[i].raw)!=after[i]:
                        P.fail('report_settings_changed','The child-boundary observation changed its original row.')
                rows=after
        i+=1
    return rows


class ChoiceFrame:
    """The already opened standard reference choice belongs to the selector."""
    def __init__(self,selector,form):
        self.selector=selector;self.ui=self;self.S,self.c=selector.S,selector.c
        self.scope=tc1c.UI_COMPOSITION.get();self.form=form
        self.window=self.scope.active()
        self.roots=self.scope.roots()

    def guard(self):
        self.scope.guard()
        if not same(self.scope.active(),self.window) or not any(same(f,self.form) for f in self.scope.forms_of(self.window)):
            P.fail('choice_window_changed','The original standard choice window changed.')
        self.selector.report_choice_guard(self.window['key'])

    def live(self,obj):
        self.guard()
        return self.scope.live(self.scope.pin_address(obj))

    def call(self,action,obj,**kw):
        self.guard()
        return P.call(self.S,action,obj,**kw)


class HierarchyReader(Scan.Reader):
    """A choice tree may not extend a selection across different levels."""
    def leaf(self):
        # Unlike an expanded-search scan, this bounded scan is explicitly
        # traversing the visible tree. Capture each branch state separately.
        return True

    def bind(self,row):
        actual=super().bind(row)
        stamp=P.signature(self.normalize(actual));flag=tree_flag(self,G.EXPANDED)
        if stamp in self.expansions and self.expansions[stamp] is not flag:
            P.fail('choice_search_incomplete','Indistinguishable choice rows have different expansion states.')
        self.expansions[stamp]=flag
        return actual


class ChoiceTree:
    def __init__(self,frame,table,columns,limit):
        self.frame=frame;self.S,self.c=frame.S,frame.c;self.table=table
        self.reader=HierarchyReader(self.S,self.c,table,limit,flat=False,anchors=list(columns))
        self.columns=columns
        self.reader.expansions={}

    def guard(self):self.frame.guard();self.reader.guard()
    def selected(self):return self.reader.selected()

    def read(self):
        self.reader.expansions={}
        self.evidence=self.reader.read()
        return [Tree.Row(dict(row),dict(row),self.reader.expansions[P.signature(row)]) for row in self.evidence.rows]

    def current(self,raw):
        value=self.reader.normalize(self.reader.bind(raw))
        return Tree.Row(value,value,self.reader.expansions[P.signature(value)])

    def position(self,rows,index):
        if [r.raw for r in rows]!=self.evidence.rows:
            P.fail('choice_changed','The ordered choice range changed.')
        self.reader.position_index(self.evidence,index)
        if self.selected()!=[rows[index].raw] or self.current(rows[index].raw)!=rows[index]:
            P.fail('choice_changed','The original tree row did not become current.')

    def move(self,action,**kw):
        if action not in ('expand','go_one_level_down'):P.fail('invalid_arguments','Only owned tree navigation is allowed here.')
        self.guard()
        current=self.selected()
        if len(current)!=1:P.fail('choice_changed','The branch is not uniquely current.')
        def verify():
            self.guard()
            if self.selected()!=current:P.fail('choice_changed','The branch changed before expansion.')
        guid=G.EXPAND_TABLE if action=='expand' else G.GO_ONE_LEVEL_DOWN
        with self.frame.scope.final_guard(guid,self.table,verify,verified_receiver=True):
            M.pair(self.S,self.c,guid,
                   self.table,middle=tc1c.mk_tree_middle((b'\xe2\xcb\x55' if kw.get('subordinates') else b'\xe1\xcb\x55') if action=='expand' else self.S.RC),
                   pad=tc1c.tree_row_pad(None))


def report_choice_range(selector,objects,table,options):
    S,c=selector.S,selector.c
    form=Choice.standard_form(objects)
    if form is None or not tc1c.UI_COMPOSITION.get():return None
    frame=ChoiceFrame(selector,form)
    columns={title:col for title,col in P.columns_for(S,c,table).items()
             if S._cell_flag(c,G.CURRENT_VISIBLE,**P.address(col)) is True}
    if not columns:return None
    view=ChoiceTree(frame,table,columns,selector.max_rows)
    try:rows=view.read()
    except tc1c.OperationError as exc:
        if exc.status not in (8,10,11,12,13,17) or not safe(c):raise
        return None  # Non-tree native choice table; keep the ordinary strict selector.
    rows=full_tree(view,rows=rows)
    if any(set(row.raw)!=set(columns) for row in rows):
        P.fail('choice_search_incomplete','The choice scan does not account for all displayed columns.')
    conditions=options.get('match')
    if conditions is None:
        column=options.get('choice_column')
        if column is None:
            found=[title for title in columns if any(row.values[title]==options['value'] for row in rows)]
            if len(found)!=1:
                P.fail('ambiguous_choice_column' if found else 'choice_not_found','The exact value does not identify one displayed column.')
            column=found[0]
        conditions={column:options['value']}
    if not set(conditions)<=set(columns):P.fail('choice_column_unavailable','The requested choice column is unavailable.')
    matches=[i for i,row in enumerate(rows) if all(row.values[k]==v for k,v in conditions.items())]
    if len(matches)!=1:P.fail('ambiguous_choice' if matches else 'choice_not_found','The exact value does not identify one selectable row.')
    n=matches[0]
    view.position(rows,n)
    if rows[n].expanded or tree_flag(view,G.CAN_BE_EXPANDED):
        P.fail('choice_not_selectable','The matching choice is a directory or an unconfirmed branch, not a verified selectable value.')
    return view,rows[n]


class ComparisonGuard(P.RowGuard):
    def check(self):
        frame=getattr(self,'frame',None)
        if frame is not None:frame.owner_guard()
        self.S._cell_window(self.c,self.window);B.live(self.S,self.c,self.table)
        for title,expected in self.witness.items():
            col=self.columns[title]
            actual=P.current_cell(self.S,self.c,self.table,col['name'],raw_value=True,exact_receiver=True)
            if actual!=expected:P.fail('current_row_changed','The original report filter row changed.')
        self.S._cell_window(self.c,self.window)

    def prove_grouped_column(self,S,table,column):
        # Authorize only the report RHS whose actual current technical
        # member was independently witnessed in the bound filter row.
        expected=getattr(self,'grouped_column',None)
        if S is not self.S or not same(table,self.table) or not same(expected,column):
            return False
        self.check()
        current=P.call(S,'get_current_item',table).get('item',[])
        return len(current)==1 and same(current[0],column)

    def focus(self,column,editing):
        self.check()
        B.live(self.S,self.c,column)
        current=P.call(self.S,'get_current_item',self.table).get('item',[])
        if len(current)!=1 or not same(current[0],column):
            P.fail('column_not_current','The original report filter column is not current.')
        if self.S._cell_flag(self.c,G.CURRENT_MODE_IS_EDIT,**P.address(self.table)) is not editing:
            P.fail('row_edit_pending','The report filter row editor state changed.')

    def finish(self,frame,column,*,cancel=False):
        with frame.scope.final_guard(G.END_EDIT_ROW,self.table,lambda:self.focus(column,True),verified_receiver=True):
            frame.call('end_edit_row',self.table,cancel=cancel)
        self.check()
        if self.S._cell_flag(self.c,G.CURRENT_MODE_IS_EDIT,**P.address(self.table)) is not False:
            P.fail('row_edit_pending','The owned report row editor did not finish.')


def clean_view(frame,view,*,expand=False):
    if Choice.status(frame.S,frame.c,view.table,frame.form)!=[]:
        P.fail('report_setting_comparison_unavailable','The standard settings table search is not confirmed empty.')
    rows=full_tree(view) if expand else view.read()
    if Choice.status(frame.S,frame.c,view.table,frame.form)!=[]:
        P.fail('report_settings_changed','The settings search changed during reading.')
    return rows


def filter_tree(frame):
    frame.call('activate',frame.one('СтраницаОтборы','Group'));frame.refresh()
    view=FilterView(frame)
    if Choice.status(frame.S,frame.c,view.table,frame.form)!=[]:
        P.fail('report_setting_comparison_unavailable','The filter table search is not confirmed empty.')
    # Expand the two fixed standard section roots before the detailed
    # inventory. The complete verified range is still read afterwards;
    # avoid rescanning every already visible leaf each time a section opens.
    view.prepare()
    first=view.first(allow_empty=True)
    expanded_roots=[]
    def open_section(row):
        v=row.values
        if (v['name']=='' and v['field'] in ('Параметры','Отборы') and v['use']==v['field'] and
                not v['comparison'] and row.expanded is False and tree_flag(view,G.CAN_BE_EXPANDED)):
            view.move('expand',subordinates=True)
            view.frame.owner_guard();expanded_roots.append(row.raw)
    if first is not None:
        open_section(first)
        if view.first().raw!=first.raw:P.fail('report_settings_changed','The first filter section changed.')
        view.move('goto_last_row');last=view.isolated()
        open_section(last)
    rows=view.full()
    if any(not any(row.raw==root for row in rows) for root in expanded_roots):
        P.fail('report_settings_changed','The standard filter section changed during expansion.')
    if Choice.status(frame.S,frame.c,view.table,frame.form)!=[]:
        P.fail('report_settings_changed','The settings filter search changed during reading.')
    return view,rows


def resume_filter_tree(frame,previous,rows):
    """Reconfirm the complete visible inventory after a canceled child editor."""
    frame.call('activate',frame.one('СтраницаОтборы','Group'));frame.refresh()
    previous.verify_revisions()
    view=FilterView(frame)
    same_surface=(same(view.table,previous.table) and
                  all(same(view.columns[k],v) for k,v in previous.columns.items()) and
                  all([o['key'] for o in view.alternatives[k]]==[o['key'] for o in v] and
                      all(same(a,b) for a,b in zip(view.alternatives[k],v)) for k,v in previous.alternatives.items()))
    if not same_surface:
        P.fail('report_settings_changed','The standard filter table was replaced after observation.')
    if same_surface and previous.mode=='multiple' and rows and Choice.status(frame.S,frame.c,view.table,frame.form)==[]:
        view.prepare();view.mode='multiple'
        first=view.first()
        if first==rows[0]:
            view.move('select_all_rows');selected=view.selected()
            if P.multiset(selected)==Tree.counts(rows) and view.first()==rows[0]:
                stable=True
                try:
                    for i,row in enumerate(rows):
                        if row.values['comparison']:continue
                        # A matching visible collection does not rule out
                        # new children of a formerly childless group. Bind
                        # each potentially expandable row and recheck its
                        # actual state, including the previously open roots.
                        view.position(rows,i)
                        if not view.same_row(view.current(row.raw),row) or (row.expanded is False and tree_flag(view,G.CAN_BE_EXPANDED)):
                            stable=False;break
                except (B.Failure,U.Failure) as exc:
                    if not safe(frame.c):raise
                    frame.owner_guard();stable=False
                if stable and view.first()==rows[0]:
                    view.move('select_all_rows');selected=view.selected()
                    if (P.multiset(selected)==Tree.counts(rows) and view.first()==rows[0] and
                            Choice.status(frame.S,frame.c,view.table,frame.form)==[]):
                        previous.verify_revisions()
                        return view,rows
    view,actual=filter_tree(frame)
    previous.verify_revisions()
    if Tree.stamp(actual)!=Tree.stamp(rows):P.fail('report_settings_changed','The original filter inventory changed during observation.')
    return view,actual


def set_editor_mode(frame,mode):
    frame.refresh();radio=frame.one('РасширенныйРежим','EditField')
    if frame.text(radio)!=mode:
        frame.call('select_option',radio,value=mode);frame.refresh()
    if frame.text(frame.one('РасширенныйРежим'))!=mode:
        P.fail('report_settings_restoration_failed','The standard settings mode could not be confirmed.')


def cancel_settings_editor(d,mode):
    r=d.report
    if mode is not None:set_editor_mode(d,mode)
    d.owner_guard();roots=P.open_windows(r.S,r.c)
    result=r.S.tc_close_window(key=d.window['key'])
    now=P.open_windows(r.S,r.c)
    if d.window['key'] in now:
        active=r.scope.active()
        if active['key'] in roots or not unchanged_windows(roots,now,opened=(active['key'],)):
            B.require_result(result);P.fail('report_settings_restoration_failed','The owned settings editor did not close.')
        # Refuse arbitrary save prompts or a question from a replaced owner.
        owner=d.parent or r
        if not any(same(o,owner.form) for o in r.scope.forms_of(owner.window)):
            P.fail('report_settings_changed','The original settings owner changed before the editor question.')
        B.require_result(r.S.tc_answer_dialog(button_title='Нет',expected_question='Настройки изменены. Сохранить изменения?',
                                             key=active['key'],handle=active.get('handle')))
    d.closed()


class StructureView(ReportTree):
    """Independent sibling witness for the standard single-row structure tree."""
    def single_complete(self,rows):
        d=self.frame
        if (d.parent is not None or not L.named_editor(d.form) or not 1<=len(rows)<=2 or
                rows[0].values!=dict(enabled='Отчет',field='Отчет',name='')):
            return False
        names=('СтруктураВарианта_Удалить','СтруктураВарианта_ПереместитьВверх','СтруктураВарианта_ПереместитьВниз')
        commands=[d.one(name,'Button') for name in names]
        if any(o.get('type')!='CommandBarButton' or
               not o['key'].startswith(self.table['key']+'.Group[СтруктураВариантаКоманднаяПанель].') for o in commands):
            return False
        def delete_state(expected):
            for _ in range(20):
                if d.flag(commands[0],G.CURRENT_ENABLE) is expected:return True
                time.sleep(.05)
            return False
        def bound(row):
            return self.selected()==[row.raw] and self.current(row.raw)==row
        # The report root is unique; the standard move commands report
        # whether a movable structure item has a sibling. Use that
        # independent evidence, never a forward move past the last row.
        # Only a direct root-to-child transition proves that the delayed
        # command update belongs to that exact child. Intermediate nodes
        # on a deeper path could leave an older enabled state behind.
        for i,row in enumerate(rows):
            if self.first()!=rows[0] or not delete_state(False):return False
            for n in range(i):
                if rows[n].expanded is not True:return False
                self.move('go_one_level_down')
                if not bound(rows[n+1]):return False
            if i:
                # Wait for the application's current-row availability
                # update to switch from the non-deletable root to this
                # movable item. Only then can disabled move commands
                # prove there are no siblings.
                if not delete_state(True) or any(d.flag(o,G.CURRENT_ENABLE) is not False for o in commands[1:]) or not bound(row):
                    return False
                self.move('go_one_level_up')
                if not bound(rows[i-1]):return False
                self.move('go_one_level_down')
                if not bound(row):return False
            if i==len(rows)-1 and row.expanded is True and not self.root_without_children(row):
                return False
        return self.first()==rows[0]


def read_structure(frame):
    frame.call('activate',frame.one('СтраницаСтруктураВарианта','Group'));frame.refresh()
    table=frame.one('СтруктураВарианта','Table')
    columns={k:frame.one(n,'EditField') for k,n in
             {'enabled':'СтруктураВариантаИспользование','field':'СтруктураВариантаПредставление',
              'name':'СтруктураВариантаЗаголовок'}.items()}
    view=StructureView(frame,table,columns,tree=True,limit=frame.report.max_rows)
    rows=clean_view(frame,view,expand=True)
    if not rows or rows[0].values['field'] not in ('Отчет','Report'):
        P.fail('report_setting_comparison_unavailable','The root of the standard report structure is unknown.')
    return view,rows


def category_rows(frame):
    """Flag-only settings can originate in structure or formatting, not just filters."""
    result=[]
    pages=(('СтраницаСоставГруппировки',('СоставГруппировки',)),
           ('СтраницаВыбранныеПоляИСортировки',('ВыбранныеПоля','Сортировка')),
           ('СтраницаОформление',('Оформление',)))
    for page,names in pages:
        group=frame.one(page,'Group')
        if frame.flag(group,G.CURRENT_VISIBLE) is not True:
            if page=='СтраницаСоставГруппировки' and frame.flag(group,G.CURRENT_VISIBLE) is False:
                continue  # this structure node has no grouping-field surface
            P.fail('report_setting_comparison_unavailable','A potential flag-setting category is not readable.',category=page)
        frame.call('activate',group);frame.refresh()
        for name in names:
            roles={'enabled':name+'Использование','field':name+'Поле'}
            if name=='Оформление':roles={'enabled':'ОформлениеИспользование','appearance':'ОформлениеЗаголовок'}
            cols={k:frame.one(n,'EditField') for k,n in roles.items()}
            view=ReportTree(frame,frame.one(name,'Table'),cols,tree=name=='ВыбранныеПоля',empty=True,limit=frame.report.max_rows)
            result.extend((name,row.values) for row in clean_view(frame,view,expand=view.tree))
    return result


class Advanced:
    """Read/change the same generated setting in the standard BSP editor."""
    def __init__(self,report):
        self.report=report;self.dialog=None;self.applied=False
        self.nested=None;self.cancel_blocked=False
        self.flag_sources=None
        self.source_list_witnesses={}
        self.deferred_lists={}

    def __enter__(self):
        self.nested=None;self.flag_sources=None
        r=self.report;r.refresh();obs=r.observation();self.source={s['index']:(s,r.read_item(s,obs)) for s in r.settings}
        command=settings_command(r)
        if not r.flag(command,G.CURRENT_VISIBLE) or not r.flag(command,G.CURRENT_ENABLE):
            P.fail('report_setting_comparison_unavailable','The standard settings command is not available.')
        d=self.dialog=Dialog(r,'click',command,L.named_editor)
        try:
            radio=d.one('РасширенныйРежим','EditField');self.mode=d.text(radio)
            if self.mode not in ('Простой','Расширенный'):P.fail('report_setting_comparison_unavailable','The report settings mode is unknown.')
            if self.mode!='Простой':d.call('select_option',radio,value='Простой');d.refresh()
            simple=L.inventory(d.form,d.objects,editor=True)
            obs=d.obs();self.simple={s['index']:s for s in simple}
            self.simple_values={};self.simple_visibility={};self.simple_presentations=set()
            for s in simple:
                ct=s['controls']
                def visible_text():
                    val=optional(lambda:obs.text(ct['value']))
                    if val is None:
                        val=optional(lambda:obs.text(ct['value'],'presentation'))
                        if isinstance(val,str):self.simple_presentations.add(s['index'])
                    return val
                self.simple_values[s['index']]=(
                    boolean(optional(lambda:obs.text(ct['use']))) if ct.get('use') else None,
                    (tuple(optional(lambda:obs.text(ct[k],'edit_text')) for k in ('period_start','period_end'))
                     if ct.get('period_button') else visible_text() if ct.get('value') else None))
                self.simple_visibility[s['index']]=optional(lambda:obs.flag(ct['value'],G.CURRENT_VISIBLE)) if ct.get('value') else None
            d.call('select_option',d.one('РасширенныйРежим','EditField'),value='Расширенный');d.refresh()
            if d.text(d.one('РасширенныйРежим'))!='Расширенный':P.fail('report_setting_comparison_unavailable','The advanced editor did not become active.')
            self.view,self.rows=filter_tree(d)
            return self
        except Exception:
            if safe(r.c) and r.opened is d:self.cancel()
            raise

    def mode_restore(self):
        set_editor_mode(self.dialog,self.mode)

    def cancel(self):
        cancel_settings_editor(self.dialog,getattr(self,'mode',None))

    def __exit__(self,typ,value,tb):
        if not self.applied and not self.cancel_blocked and self.report.opened is self.dialog and safe(self.report.c):self.cancel()

    def catalogue(self,*,flags=False):
        if self.nested is not None and (not flags or self.flag_sources is not None):return
        r=self.report;d=self.dialog
        view,structure=read_structure(d)
        nested=[];sources=[('СтруктураВарианта',row.values) for row in structure[1:]]
        for index,row in enumerate(structure[1:],1):
            view.position(structure,index)
            button=d.one('СтруктураВарианта_Изменить','Button')
            if button.get('type')!='CommandBarButton' or not button['key'].startswith(view.table['key']+'.Group[СтруктураВариантаКоманднаяПанель].'):
                P.fail('report_setting_comparison_unavailable','The standard structure editor command is unknown.')
            # The form updates this button on an application timer. Wait for
            # a positive observation, not an assumed enabled state.
            for _ in range(20):
                if d.flag(button,G.CURRENT_ENABLE) is True:break
                time.sleep(.05)
            def verify():
                d.owner_guard();view.guard()
                if (view.selected()!=[row.raw] or view.current(row.raw)!=row or
                        not d.flag(button,G.CURRENT_VISIBLE) or not d.flag(button,G.CURRENT_ENABLE)):
                    P.fail('report_settings_changed','The original structure row or its editor command changed.')
            child=Dialog(r,'click',button,lambda f:L.named_editor(f) and f.get('form_name')==d.form.get('form_name'),
                         parent=d,navigation_guard=verify)
            mode=None;cancel_button=False
            try:
                radio=child.one('РасширенныйРежим')
                if child.flag(radio,G.CURRENT_VISIBLE) is False:
                    # Standard editing of a grouping has no simple mode:
                    # its mode selector is hidden and its own cancel button
                    # is "Отмена" rather than the root applying "Закрыть".
                    cancel_button=(child.one('Закрыть','Button').get('title')=='Отмена' and
                                   child.one('ЗакрытьИСформировать','Button').get('title')=='Завершить редактирование')
                    if not cancel_button or child.one('СтраницаОтборы','Group').get('title')!='Фильтры':
                        P.fail('report_setting_comparison_unavailable','The nested advanced-only editor could not be established.')
                else:
                    mode=child.text(radio)
                    if mode not in ('Простой','Расширенный'):
                        P.fail('report_setting_comparison_unavailable','A nested settings editor has an unknown mode.')
                    set_editor_mode(child,'Расширенный')
                _,rows=filter_tree(child);nested.extend((index,row.values) for row in rows)
                if flags:sources.extend(category_rows(child))
            finally:
                if safe(r.c) and r.opened is child:
                    if cancel_button:child.close('Закрыть')
                    else:cancel_settings_editor(child,mode)
            d.call('activate',d.one('СтраницаСтруктураВарианта','Group'));d.refresh()
            if not same(d.one('СтруктураВарианта','Table'),view.table):
                P.fail('report_settings_changed','The original structure table was replaced.')
        _,actual=read_structure(d)
        if actual!=structure:P.fail('report_settings_changed','The report structure changed during observation.')
        if flags:sources.extend(category_rows(d))
        self.view,self.rows=resume_filter_tree(d,self.view,self.rows)
        self.nested=nested
        if flags:self.flag_sources=sources

    def source_list_stamp(self,setting,item):
        r=self.report
        controls=tuple((role,o['key'],o['handle'],r.scope.revision(o['key']))
                       for role,o in sorted(setting['controls'].items()))
        return (shape(setting,r.form),item['enabled'],item['value'],controls)

    def confirm_source_list(self,setting,item,simple_value):
        """Prove a shortened hidden simple value through the original quick field."""
        index=setting['index'];stamp=self.source_list_stamp(setting,item)
        if index in self.source_list_witnesses:
            old,values=self.source_list_witnesses[index]
            if old!=stamp:
                P.fail('report_settings_changed','The original list source changed while establishing its filter.')
            if not shortened_list_matches(simple_value,item['value'],values):
                P.fail('report_setting_comparison_unavailable','The separate source values do not confirm the linked filter.')
            return True
        r=self.report
        # The advanced RHS is often an ordinary application choice, not a
        # list reader. Never enter it just to reconstruct a visible quick
        # setting. Restore our editor and use the original field instead.
        self.cancel()
        actual=r.by_index(setting);observed=r.read_item(actual)
        if self.source_list_stamp(actual,observed)!=stamp:
            P.fail('report_settings_changed','The original list source changed while restoring the report.')
        values=current_values(r,actual['controls']['value']);r.leave_list_focus(actual)
        if not shortened_list_matches(simple_value,item['value'],values):
            P.fail('report_setting_comparison_unavailable','The separate source values do not confirm the linked filter.')
        if self.source_list_stamp(r.by_index(actual),r.read_item(actual))!=stamp:
            P.fail('report_settings_changed','The original list source changed during its readback.')
        self.source_list_witnesses[index]=(stamp,tuple(values))
        self.__enter__()
        return False  # A new owned editor requires a fresh complete binding.

    def match(self,setting,*,defer_list=False):
        index=setting['index']
        if index not in self.source:
            P.fail('report_settings_changed','The original generated report setting is unavailable.')
        source,item=self.source[index];simple=self.simple.get(index)
        if (source['name']!=setting['name'] or source['kind']!=setting['kind'] or
                set(source['controls'])!=set(setting['controls']) or
                any(not same(o,source['controls'][k]) for k,o in setting['controls'].items())):
            P.fail('report_settings_changed','The original generated report setting was replaced.')
        witnessed=getattr(self,'source_list_witnesses',{}).get(index)
        if witnessed is not None and self.source_list_stamp(source,item)!=witnessed[0]:
            P.fail('report_settings_changed','The original list source changed while establishing its filter.')
        def generated(s):
            return {k:(o.get('name'),o.get('class'),o.get('type')) for k,o in s['controls'].items() if k in ('use','value','comparison')}
        if (not simple or simple['name']!=source['name'] or generated(simple)!=generated(source) or
                sum(s['name']==source['name'] for s in self.simple.values())!=1):
            P.fail('report_setting_comparison_unavailable','The simple editor does not establish the same user setting.')
        enabled,value=self.simple_values[index]
        expected=item['value']
        if source['kind']=='period' and source['controls'].get('period_button'):
            expected=tuple(item['details'].get('period',{}).get(k) for k in ('start_text','end_text'))
        if enabled!=item['enabled'] or source['controls'].get('use') and type(enabled) is not bool:
            P.fail('report_setting_comparison_unavailable','The source and simple setting values disagree.')
        self.catalogue(flags=source['kind']=='flag')
        candidates=[(i,row) for i,row in enumerate(self.rows) if row.values['name']==source['name'] or row.values['field']==source['name']]
        nested=[dict(node=i,**v) for i,v in self.nested if v['name']==source['name'] or v['field']==source['name']]
        other=[dict(category=category,**v) for category,v in ((self.flag_sources or ()) if source['kind']=='flag' else ()) if
               source['name'] in (v.get('name'),v.get('field'),v.get('appearance'))]
        if len(candidates)!=1 or nested or other:
            P.fail('report_setting_comparison_unavailable','The complete filter/parameter tree does not uniquely identify this setting.',
                   candidates=[row.values for _,row in candidates]+nested+other)
        n,row=candidates[0];v=row.values
        if v['name']!=source['name'] or v['field']!=source['name'] or (enabled is not None and boolean(v['use']) is not enabled):
            P.fail('report_setting_comparison_unavailable','The advanced setting does not have the same name, field and use state.')
        actual=v['right_value'] if v['comparison'] else v['parameter_value']
        if source['kind']!='period' and item['value_status']=='read' and actual!=item['value']:
            P.fail('report_setting_comparison_unavailable','The advanced right value disagrees with the quick setting.')
        # The standard grouped field cells echo the same text for several
        # columns. Bind the actual current role, and for a parameter prove
        # its separate native value column (the filter RHS is absent).
        if v['comparison']:
            confirmed=self.view.prove_role(self.rows,n,'ОтборыПоле')
        else:
            confirmed=(v['right_value'] is None and v['parameter_value'] is not None and
                       self.view.prove_role(self.rows,n,'ОтборыЗначение'))
        if not confirmed:
            P.fail('report_setting_comparison_unavailable','The row is not an independently confirmed filter leaf or parameter.')
        if item['value_status']=='read' and value!=expected:
            # Some standard simple-mode controls are explicitly hidden and
            # provide only an abbreviated display. Do not activate a hidden
            # control or infer the list by splitting its presentation.
            # Confirm the separate values through the original quick
            # field, in addition to the exact quick/advanced values.
            if not (v['comparison'] in LIST_COMPARISONS and isinstance(value,str) and isinstance(expected,str) and
                    self.simple_visibility.get(index) is False and index in self.simple_presentations and
                    len(value)>=BSP_LIST_LABEL_LIMIT+3 and '...' in value and actual==expected):
                P.fail('report_setting_comparison_unavailable','The source and simple setting values disagree.')
            if defer_list:
                self.deferred_lists[index]=(v['comparison'],expected,value)
            elif not self.confirm_source_list(source,item,value):
                return self.match(setting,defer_list=defer_list)
        return n,row

    def detail(self,setting,item):
        try:i,row=self.match(setting,defer_list=True)
        except (B.Failure,U.Failure) as exc:
            # An unavailable property of one setting must not hide other
            # readable settings. Only continue when the owned editor and
            # its clean filter table are still confirmed.
            d=self.dialog;r=self.report
            if getattr(self,'cancel_blocked',False) or not safe(r.c) or r.opened is not d:raise
            d.owner_guard()
            if r.S._cell_flag(r.c,G.CURRENT_MODE_IS_EDIT,**P.address(self.view.table)) is not False:raise
            item['comparison_status']='unavailable';item['comparison_error']=str(exc);return
        v=row.values
        if setting['index'] in self.deferred_lists:
            # Do not publish the operator as read until the original field
            # has independently supplied the full structured list.
            self.report.deferred_list_comparisons[setting['index']]=self.deferred_lists[setting['index']]
            item.update(comparison=None,comparison_status='unavailable',
                        comparison_error='The separate source values have not yet been confirmed.')
            return
        item.update(comparison=v['comparison'] or None,comparison_status='read' if v['comparison'] else 'not_applicable')
        if item['kind']=='flag':
            if v['comparison'] in NO_RIGHT_VALUE:
                item.update(value=None,value_status='not_applicable',details_status='not_applicable')
                return
            actual=v['right_value'] if v['comparison'] else v['parameter_value']
            if isinstance(actual,str):
                item.update(value=actual,value_status='read')
            else:
                item.update(value=None,value_status='unavailable',details_status='unavailable',
                            details_error='The actual hidden setting value could not be read.')
                return
        if item['kind']=='flag' and v['comparison'] in LIST_COMPARISONS:
            try:
                item['details']['values']=self.read_right_values(i,row)
                item['details_status']='read'
            except (B.Failure,U.Failure) as exc:
                if self.cancel_blocked or not safe(self.report.c) or self.report.opened is not self.dialog:raise
                self.dialog.owner_guard()
                item['details_status']='unavailable';item['comparison_error']=str(exc)
        if not v['comparison'] and item['kind']!='period':item['details_status']='not_applicable'

    def right_guard(self,i,row):
        d=self.dialog;r=self.report;view=self.view
        comparison=row.values['comparison'];column=view.columns['value']
        if not comparison or comparison in NO_RIGHT_VALUE or column.get('type')!='InputField':
            P.fail('report_setting_value_unavailable','No right-hand value editor was established for the filter.')
        view.position(self.rows,i)
        if not view.prove_role(self.rows,i,column['name']):
            P.fail('report_setting_value_unavailable','The actual right-hand value column could not be identified.')
        for guid,wanted in ((G.CURRENT_VISIBLE,True),(G.CURRENT_ENABLE,True),(G.CURRENT_READONLY,False)):
            if d.flag(column,guid) is not wanted:
                P.fail('report_setting_value_unavailable','The linked right-hand value editor is not confirmed writable.')
        stable={k:row.values[k] for k in ('name','field','comparison')}
        if sum(all(q.values.get(k)==v for k,v in stable.items()) for q in self.rows)!=1:
            P.fail('report_setting_comparison_unavailable','The right-hand value row cannot be uniquely bound.')
        guard=ComparisonGuard(r.S,r.c,view.table,d.window['key'],view.columns,stable,exact_receiver=True)
        guard.frame=d;guard.grouped_column=column;guard.check()
        return guard,column

    def read_right_values(self,i,row):
        if row.values['comparison'] not in LIST_COMPARISONS:
            P.fail('report_setting_value_unavailable','The actual filter comparison does not use a list.')
        guard,column=self.right_guard(i,row);d=self.dialog;r=self.report;table=self.view.table
        token=P.ROW.set(guard)
        try:
            source=MV.Source(r.S,r.c,r.scope,column['key'],column['handle'],dict(max_rows=r.max_rows))
            try:
                source.prepare(guard=guard);values=source.read()
            finally:
                # The row was clean before opening our editor. Do not leave
                # its temporary edit session behind on a safe refusal.
                if safe(r.c):
                    self.cancel_blocked=True
                    d.owner_guard()
                    mode=r.S._cell_flag(r.c,G.CURRENT_MODE_IS_EDIT,**P.address(table))
                    if mode is True and source.owned_row_edit:guard.finish(d,column,cancel=True)
                    elif mode is not False:
                        P.fail('report_settings_restoration_failed','The list row editor is not confirmed as owned; it was left open.')
                    P.ensure_selection_pending(r.S,r.c,d.form)
                    B.ensure_pending(r.S,r.c,None);B.ensure_area_pending(r.S,r.c,d.form['key'])
                    P.ensure_clean_form(r.S,r.c,d.form,spreadsheet=True,documents=True)
                    guard.check()
                    actual=self.view.current(row.raw)
                    if (r.S._cell_flag(r.c,G.CURRENT_MODE_IS_EDIT,**P.address(table)) is not False or
                            not self.view.same_row(actual,row) or actual.values['right_value']!=row.values['right_value']):
                        P.fail('report_settings_restoration_failed','The original filter row changed during list reading.')
                    self.cancel_blocked=False
            if not safe(r.c):
                P.fail('report_settings_restoration_failed','The list editor restoration could not be confirmed.')
            return values
        finally:P.ROW.reset(token)

    def prepare_right(self,setting,entry,*,bound=None):
        i,row=self.match(setting) if bound is None else bound
        if 'period' in entry:
            P.fail('report_setting_value_unavailable','No linked standard period editor has been established for the hidden value.')
        desired=entry.get('comparison',row.values['comparison'])
        if desired in NO_RIGHT_VALUE:
            P.fail('report_setting_value_unavailable','The requested comparison has no right-hand value.')
        if desired!=row.values['comparison']:
            # The operator choices have already been read from this exact
            # filter. Right-hand editor applicability is a dependency of the
            # new draft operator; check it before its eventual application.
            if row.values['comparison'] in NO_RIGHT_VALUE:return None
        self.right_guard(i,row)
        if row.values['comparison'] in LIST_COMPARISONS and list_value(entry):
            return self.read_right_values(i,row)
        return None

    def apply_right(self,entry,i,row):
        guard,column=self.right_guard(i,row);r=self.report;d=self.dialog;view=self.view
        token=P.ROW.set(guard)
        try:
            selection=entry.get('select')
            if list_value(entry):
                result=r.selection('select_values',column,with_limits(selection or dict(values=entry['values']),r),frame=d)
                if result.get('verified') is not True or not isinstance(result.get('values_after'),list):
                    P.fail('value_not_confirmed','The accepted separate filter values are unknown.')
                witness=dict(hidden_values=result['values_after'],list_changed=result.get('changed'))
            elif selection or entry.get('value'):
                result=scalar_selection(r,column,selection or dict(value=entry['value']),frame=d)
                witness=dict(hidden_value=result.get('presentation'),hidden_verification=result.get('verification'),
                             hidden_selected=True)
            else:
                wanted=entry.get('text',entry.get('value'))
                witness=self.input_right(guard,column,wanted)
            guard.check()
            if r.S._cell_flag(r.c,G.CURRENT_MODE_IS_EDIT,**P.address(view.table)) is True:
                guard.finish(d,column)
            guard.check()
            if r.S._cell_flag(r.c,G.CURRENT_MODE_IS_EDIT,**P.address(view.table)) is not False:
                P.fail('row_edit_pending','The filter row did not finish editing.')
            actual=P.current_cell(r.S,r.c,view.table,column['name'],raw_value=True,exact_receiver=True)
            if 'hidden_value' in witness and actual!=witness['hidden_value']:
                P.fail('value_not_confirmed','The accepted hidden filter value changed after editing.')
            if 'hidden_values' in witness and not MV.compatible_presentation(witness['hidden_values'],actual):
                P.fail('value_not_confirmed','The accepted hidden list presentation changed after editing.')
            return witness
        finally:P.ROW.reset(token)

    def input_right(self,guard,column,wanted):
        r=self.report;d=self.dialog;table=guard.table
        guard.focus(column,False)
        before=P.current_cell(r.S,r.c,table,column['name'],raw_value=True,exact_receiver=True)
        if before==wanted:return dict(hidden_value=before,hidden_verification='exact')
        # Bind the actual row and editor before input and acceptance, not
        # merely the displayed column as in the general cell-text action.
        with d.scope.final_guard(G.CHANGE_ROW,table,lambda:guard.focus(column,False),verified_receiver=True):
            d.call('change_row',table)
        guard.focus(column,True)
        guid=G.CLEAR if wanted=='' else G.INPUT_TEXT
        with r.mutation(),d.scope.final_guard(guid,column,lambda:guard.focus(column,True),verified_receiver=True):
            d.call('input_text',column,text=wanted,finish=False)
        guard.focus(column,True)
        edit=B.read_property(r.S,r.c,column,'edit_text')
        if edit!=wanted and not r.S._numeric_equivalent(edit,wanted):
            P.fail('value_not_confirmed','The bound right-hand editor did not accept the requested input.')
        if d.flag(column,G.DROP_LIST_IS_OPEN) is not False:
            P.fail('choice_not_completed','The filter input opened a choice list. Use an exact value selection.')
        guard.finish(d,column)
        actual=P.current_cell(r.S,r.c,table,column['name'],raw_value=True,exact_receiver=True)
        if actual==wanted:verification='exact'
        elif r.S._numeric_equivalent(actual,wanted):verification='numeric_equivalent'
        else:P.fail('value_not_confirmed','The accepted filter cell differs from the requested input.')
        return dict(hidden_value=actual,hidden_verification=verification)

    def set(self,setting,value,*,entry=None,bound=None):
        i,row=self.match(setting) if bound is None else bound;d=self.dialog;r=self.report
        if not row.values['comparison']:P.fail('report_setting_comparison_unavailable','This setting has no comparison operator.')
        if value is None:value=row.values['comparison']
        if row.values['comparison']==value and entry is None:return {}
        view=self.view;view.position(self.rows,i)
        col=view.columns['comparison'];stable={'name':row.values['name'],'field':row.values['field']}
        if sum(all(q.values.get(k)==v for k,v in stable.items()) for q in self.rows)!=1:
            P.fail('report_setting_comparison_unavailable','The comparison row cannot be independently identified.')
        if value!=row.values['comparison']:
            guard=ComparisonGuard(r.S,r.c,view.table,d.window['key'],view.columns,stable,exact_receiver=True)
            guard.frame=d
            token=P.ROW.set(guard);strict=V.STRICT.set(True)
            try:
                guard.check()
                result=r.selection('select_value',col,dict(value=value,timeout=r.timeout,max_rows=r.max_rows),frame=d)
                if result.get('accepted_value_verified') is not True:
                    P.fail('value_not_confirmed','The report comparison was not accepted.')
                guard.check()
                if r.S._cell_flag(r.c,G.CURRENT_MODE_IS_EDIT,**P.address(view.table)) is True:
                    guard.finish(d,col)
                guard.check()
                if P.current_cell(r.S,r.c,view.table,col['name'],exact_receiver=True)!=value:
                    P.fail('value_not_confirmed','The report comparison changed after editing.')
            finally:V.STRICT.reset(strict);P.ROW.reset(token)
        witness={}
        if entry is not None:
            self.view,self.rows=filter_tree(d)
            hits=[(i,q) for i,q in enumerate(self.rows) if all(q.values.get(k)==v for k,v in stable.items())]
            if len(hits)!=1 or hits[0][1].values['comparison']!=value:
                P.fail('report_settings_changed','The filter row changed while applying its comparison.')
            witness=self.apply_right(entry,*hits[0])
        self.mode_restore()
        with r.mutation():d.close('Закрыть')
        self.applied=True
        return witness

    def prepare_comparison(self,setting,value,*,bound=None):
        i,row=self.match(setting) if bound is None else bound;d=self.dialog
        if not row.values['comparison']:
            P.fail('report_setting_comparison_unavailable','This setting has no comparison operator.')
        if row.values['comparison']!=value:
            view=self.view;view.position(self.rows,i)
            col=view.columns['comparison']
            stable={k:row.values[k] for k in ('name','field')}
            if sum(all(q.values.get(k)==v for k,v in stable.items()) for q in self.rows)!=1:
                P.fail('report_setting_comparison_unavailable','The comparison row cannot be independently identified.')
            guard=ComparisonGuard(d.S,d.c,view.table,d.window['key'],view.columns,stable,exact_receiver=True)
            guard.frame=d
            token=P.ROW.set(guard)
            try:MV.exact_item(choice_names(d,col,table=view.table,guard=guard),value)
            finally:P.ROW.reset(token)
        return row.values['comparison']


def with_limits(options,report):
    return dict(options,max_rows=min(options.get('max_rows',report.max_rows),report.max_rows),
                timeout=min(options.get('timeout',report.timeout),report.timeout))


def scalar_selection(report,obj,options,*,frame=None):
    token=V.STRICT.set(True);chooser=V.REPORT_CHOICE.set(True)
    try:
        result=report.selection('select_value',obj,with_limits(options,report),frame=frame)
    finally:V.REPORT_CHOICE.reset(chooser);V.STRICT.reset(token)
    if result.get('accepted_value_verified') is not True and not (options.get('text') is not None and result.get('verification')=='numeric_equivalent'):
        P.fail('value_not_confirmed','The selected value was not confirmed.',selection=result)
    return result


def current_values(report,obj):
    source=MV.Source(report.S,report.c,report.scope,obj['key'],obj['handle'],dict(max_rows=report.max_rows))
    report.ui_changed=True
    source.prepare();result=source.read()
    return result


def choice_names(frame,obj,*,table=None,guard=None):
    """Read the actual choice list in an owned control; never select a probe."""
    S,c=frame.S,frame.c
    if table is not None:
        if S._cell_flag(c,G.CURRENT_MODE_IS_EDIT,**P.address(table)) is not False:
            P.fail('row_edit_pending','The comparison row already has an editor.')
    before=frame.obs().text(obj) if table is None else P.current_cell(S,c,table,obj['name'],exact_receiver=True)
    editor_started=False
    try:
        frame.call('activate',obj)
        if guard:guard.check()
        if table is not None:
            current=P.call(S,'get_current_item',table).get('item',[])
            if len(current)!=1 or not same(current[0],obj):
                P.fail('column_not_current','The comparison column is not current.')
            mode=S._cell_flag(c,G.CURRENT_MODE_IS_EDIT,**P.address(table))
            if mode is not False:
                P.fail('row_edit_pending','The comparison row editor changed during activation.')
            # Open a real row editor before querying the cell's list.
            # OPEN_DROP_LIST on the display-only cell is not supported.
            frame.call('change_row',table)
            editor_started=True
            frame.guard()
            if guard:guard.check()
            if S._cell_flag(c,G.CURRENT_MODE_IS_EDIT,**P.address(table)) is not True:
                P.fail('report_setting_comparison_unavailable','The comparison row editor did not open.')
        frame.call('open_drop_list',obj)
        if frame.flag(obj,G.DROP_LIST_IS_OPEN) is not True:
            P.fail('report_setting_comparison_unavailable','The comparison choice list could not be opened.')
        values=P.collection(S,c,obj,choices=True,exact_receiver=True)
        if not values:P.fail('report_setting_comparison_unavailable','The comparison choice list is empty or unavailable.')
        return values
    finally:
        if safe(c):
            frame.guard()
            if table is None or editor_started:
                opened=frame.flag(obj,G.DROP_LIST_IS_OPEN)
                if opened is True:frame.call('close_drop_list',obj)
            if table is not None:
                mode=S._cell_flag(c,G.CURRENT_MODE_IS_EDIT,**P.address(table))
                if mode is True and editor_started:
                    if guard:guard.check()
                    if isinstance(guard,ComparisonGuard):guard.finish(frame,obj,cancel=True)
                    else:frame.call('end_edit_row',table,cancel=True)
                elif mode is not False:
                    P.fail('row_edit_pending','The temporary comparison editor state is unknown.')
            if guard:guard.check()
            after=frame.obs().text(obj) if table is None else P.current_cell(S,c,table,obj['name'],exact_receiver=True)
            if after!=before:
                P.fail('report_settings_restoration_failed','The comparison changed during its choice-list observation.')


LIST_COMPARISONS=frozenset(('В списке','Не в списке','In list','Not in list'))
NO_RIGHT_VALUE=frozenset(('Заполнено','Не заполнено','Filled','Not filled'))
BSP_LIST_LABEL_LIMIT=25


def shortened_list_matches(simple,full,values):
    # The confirmed hidden BSP GetDataPresentation of a list abbreviates
    # each displayed item after 25 characters, not the entire joined list.
    # Reconstruct that representation from structurally read source values.
    # Never split either of the displayed strings (labels may contain '; ').
    if not all(isinstance(v,str) for v in values) or '; '.join(values)!=full:
        return False
    labels=[v[:BSP_LIST_LABEL_LIMIT]+'...' if len(v)>BSP_LIST_LABEL_LIMIT else v for v in values]
    abbreviated='; '.join(labels)
    return abbreviated!=full and simple==abbreviated


def has_value(entry):
    return any(k in entry for k in VALUE_KEYS)


def list_value(entry):
    return 'values' in entry or 'values' in entry.get('select',{})


def check_applicability(item,entry):
    comparison=entry.get('comparison',item['comparison'])
    if not has_value(entry):return
    if comparison in NO_RIGHT_VALUE:
        P.fail('report_setting_value_unavailable','The requested comparison has no right-hand value.')
    if comparison in LIST_COMPARISONS and not list_value(entry):
        P.fail('report_setting_value_unavailable','Use values or a multi-value select for this list comparison.')
    if comparison and comparison not in LIST_COMPARISONS and list_value(entry):
        P.fail('report_setting_value_unavailable','The confirmed comparison does not accept a list.')
    if ('value' in entry and not entry['value'] or 'text' in entry and not entry['text']) and item['comparison_status'] not in ('read','not_applicable'):
        P.fail('report_setting_value_unavailable','The scalar editor must be confirmed before clearing it.')


def observed_change(before,after):
    if not isinstance(after,dict):return None
    known=[]
    if type(before.get('enabled')) is bool and type(after.get('enabled')) is bool:
        known.append(before['enabled']!=after['enabled'])
    for field in ('value','comparison'):
        if before.get(field+'_status')==after.get(field+'_status')=='read':
            known.append(before.get(field)!=after.get(field))
    a,b=before.get('details',{}),after.get('details',{})
    if isinstance(a.get('values'),list) and isinstance(b.get('values'),list):
        known.append(Counter(a['values'])!=Counter(b['values']))
    if a.get('period',{}).get('mode') and b.get('period',{}).get('mode'):
        known.append(any(a['period'].get(k)!=b['period'].get(k) for k in ('mode','preset','start','end')))
    return True if any(known) else None


def confirmed_change(before,after,entry,witness):
    if observed_change(before,after) is True:return True
    a=before.get('details',{});b=after.get('details',{})
    if (witness.get('selected') or witness.get('hidden_selected')) and entry.get('select',{}).get('match'):
        return None  # An equal display does not identify the previous reference.
    if 'period' in witness:
        if not a.get('period',{}).get('mode') or not b.get('period',{}).get('mode'):return None
    elif 'values' in witness or 'hidden_values' in witness:
        if not isinstance(a.get('values'),list) or not isinstance(b.get('values'),list):return None
        requested=entry.get('values',entry.get('select',{}).get('values',[]))
        if any(isinstance(v,dict) and 'match' in v for v in requested) and witness.get('list_changed') is not False:
            return None
    elif has_value(entry):
        if before.get('value_status')!='read' or after.get('value_status')!='read':return None
    if 'comparison' in entry and before.get('comparison_status')!='read':return None
    return False


def portable_surface(report):
    """A title in a generic report host is not a portable report identity."""
    report.refresh()
    form=report.form
    name=form.get('form_name') or ''
    title=report.scope.lookup(form['key']).get('title')
    names=[s['name'] for s in report.settings]
    # A metadata-specific form and exact visible variant title, with unique
    # named settings and their relative generated roles. Do not store an
    # arbitrary run-time form UUID or the numeric user-setting indices.
    if not name.startswith(('Отчет.','Report.')) or not title or len(set(names))!=len(names) or not all(names):
        P.fail('recording_incomplete','The report variant and its quick settings have no unique portable locator.')
    return dict(title=title,settings=[shape(s,form,portable=True) for s in report.settings])


def recording_payload(report,items):
    surface=portable_surface(report)
    requested=[]
    for item in items:
        s=report.select(item)
        requested.append(dict(name=s['name'],**{k:v for k,v in item.items() if k in OPTION_KEYS}))
    step=dict(schema_version=1,action='set_report_settings',form_name=report.form['form_name'],
              path='',options=dict(settings=requested,max_rows=report.max_rows,timeout=report.timeout),
              surface=surface,outcome='ok')
    validate_recorded(step)
    return step


def validate_recorded(step):
    def reject():
        P.fail('invalid_scenario','Invalid recorded quick report settings or portable report locator.')
    if (not isinstance(step,dict) or set(step)!={'schema_version','action','form_name','path','options','surface','outcome'} or
            type(step['schema_version']) is not int or step['schema_version']!=1 or step['action']!='set_report_settings' or
            step['outcome']!='ok' or step['path']!='' or not isinstance(step['form_name'],str) or
            not step['form_name'].startswith(('Отчет.','Report.'))):
        reject()
    options=step['options']
    if not isinstance(options,dict) or set(options)!={'settings','max_rows','timeout'} or public_error('set_report_settings',options):
        reject()
    items=entries(options['settings'])
    if any('name' not in item for item in items) or len({i['name'] for i in items})!=len(items):
        reject()
    surface=step['surface']
    if (not isinstance(surface,dict) or set(surface)!={'title','settings'} or not isinstance(surface['title'],str) or
            not surface['title'] or not isinstance(surface['settings'],list) or not surface['settings']):
        reject()
    names=[]
    for s in surface['settings']:
        if (not isinstance(s,dict) or set(s)!={'name','kind','roles'} or not isinstance(s['name'],str) or not s['name']
                or s['kind'] not in ('field','flag','period') or not isinstance(s['roles'],dict) or not s['roles']
                or not set(s['roles'])<=set(('use','value','comparison','period_start','period_end','period_button'))):
            reject()
        names.append(s['name'])
        for role,v in s['roles'].items():
            if (not isinstance(v,dict) or set(v)!={'path','cls','type'} or v['cls']!=('Button' if role=='period_button' else 'EditField')
                    or not isinstance(v['type'],str) or not isinstance(v['path'],str)
                    or not re.fullmatch(r'(?:\.[A-Za-z][A-Za-z0-9_]*\[[^\[\]\r\n\x00]+\])+',v['path'])
                    or re.search(r'\.(?:MainFrame|SecondaryFrame|HomePage|ManagedForm|UnmanagedForm)\[',v['path'])):
                reject()
    if len(set(names))!=len(names) or any(i['name'] not in names for i in items):reject()


def replay(S,c,step):
    validate_recorded(step)
    options=step['options']
    def operation(scope):
        window=scope.active()
        forms=[f for f in scope.forms_of(window) if f.get('form_name')==step['form_name']]
        if len(forms)!=1:P.fail('form_unavailable','The recorded report form is missing or ambiguous.')
        form=forms[0]
        report=Report(S,c,scope,form['key'],form['handle'],options['max_rows'],options['timeout'])
        if portable_surface(report)!=step['surface']:
            P.fail('recorded_report_changed','The report variant or the recorded setting roles changed.')
        return run(S,c,'set_report_settings',form['key'],form['handle'],**options)
    return M.composed(S,c,'set_report_settings',options,operation,seconds=options['timeout'])


def recorded(report,items,include_details):
    S,c,scope=report.S,report.c,report.scope
    track=getattr(c,'_track',None)
    action='get_report_settings' if items is None else 'set_report_settings'
    operation=lambda:report.inspect(include_details) if items is None else set_settings(report,items)
    if track is None or not S._state.get('rec_active') or B._NATIVE_RECORD_OWNER.get() is c:
        return operation()
    if items is not None:
        step=recording_payload(report,items)
        return Recording.recorded_minor(S,c,scope,step,operation)
    if not include_details:return operation()
    report.clean()  # refusal before stopping any active native recording
    # Observing details opens native owned dialogs but is not a scenario
    # action. Stop the native fragment and suppress its internal steps.
    native=B.begin_record(S,c,action);start=len(track);token=B._NATIVE_RECORD_OWNER.set(c)
    result=None
    try:
        try:result=operation()
        except Exception as exc:
            result=report.interrupted_read(exc)
        return result
    finally:
        B._NATIVE_RECORD_OWNER.reset(token);del track[start:]
        if result is not None and safe(c) and not scope.unknown and scope.pair is None and report.opened is None:
            B.finish_record(S,c,native,action,result)
        else:
            S._ui_operations.record_loss(scope,action)


def set_settings(report,entries):
    r=report;r.stage='preflight'
    targets=[r.select(e) for e in entries]
    if len({s['index'] for s in targets})!=len(targets):P.fail('ambiguous_report_setting','Several entries resolve to the same setting.')
    records=[dict(index=i,name=s['name'],status='not_executed',before=r.read_item(s),after=None,verified=None)
             for i,s in enumerate(targets)]
    completed=[];started=None;error=None;failure_stage=None;periods={};preapplied=set()
    try:
        # A request for a list is not evidence that an empty input buffer
        # on the current field is the list editor rather than manual erase.
        r.clean()
        form_state=r.form_writable(r.observation(),r.form)
        if form_state is not True:
            P.fail('readonly' if form_state is False else 'availability_unconfirmed',
                   'The original report form is not confirmed writable.')
        # Static applicability and all nested addresses before any mutation.
        for s,e,rec in zip(targets,entries,records):
            ct=s['controls']
            if 'enabled' in e and not ct.get('use'):P.fail('report_setting_use_unavailable','No use checkbox belongs to this setting.',name=s['name'])
            hidden_value=has_value(e) and not ct.get('value') and not ct.get('period_button')
            if hidden_value and 'period' in e:
                P.fail('report_setting_value_unavailable','No confirmed period editor belongs to this quick setting.',name=s['name'])
            if s['kind']=='period' and any(k in e for k in VALUE_KEYS if k!='period'):
                P.fail('invalid_report_settings','Use period={start,end} or {preset} for this period.')
            if has_value(e) and ct.get('value') and ct['value'].get('type')=='CheckBoxField':
                value=e.get('value')
                actual=rec['before']['value']
                if (value not in ('Да','Нет','Yes','No') or
                        actual in ('Да','Нет') and value not in ('Да','Нет') or
                        actual in ('Yes','No') and value not in ('Yes','No')):
                    P.fail('report_setting_value_unavailable','Use an exact localized Yes/No value for this checkbox parameter.')
            elif has_value(e) and not hidden_value and not ('period' in e or ct.get('value',{}).get('type')=='InputField'):
                P.fail('report_setting_value_unavailable','The requested value route is not supported by this control.')
            if ct.get('use') and rec['before']['enabled'] is None:
                P.fail('value_unavailable','The initial use flag is unknown.')
            if ct.get('use') and (has_value(e) or 'enabled' in e) and (rec['before']['enabled'] is not e.get('enabled',True) or
                    has_value(e) and rec['before']['enabled'] is False and rec['before']['writable'] is not True):
                r.require_writable(ct['use'],s)
            if has_value(e) and not hidden_value:
                obj=ct.get('period_button') or ct['value']
                # A disabled use flag can govern the value's availability.
                # The freshly enabled value is checked again before editing.
                if rec['before']['enabled'] is not False or rec['before']['writable'] is True:
                    r.require_writable(obj,s)
                    if 'period' in e:
                        period=periods[s['index']]=Period(r,s)
                        rec['before']['details']['period']=period.prepare(e['period'])
            if 'comparison' in e and ct.get('comparison'):
                r.require_writable(ct['comparison'],s)
                if rec['before']['comparison']!=e['comparison']:
                    r.ui_changed=True
                    MV.exact_item(choice_names(r,ct['comparison']),e['comparison'])
        hidden=[(s,e,rec) for s,e,rec in zip(targets,entries,records) if not s['controls'].get('comparison') and (
            'comparison' in e or e.get('value')=='' or 'text' in e or has_value(e) and not (
                s['controls'].get('value') or s['controls'].get('period_button')))]
        if hidden:
            with Advanced(r) as adv:
                for s,e,rec in hidden:
                    bound=adv.match(s);_,row=bound
                    if 'comparison' in e and not row.values['comparison']:P.fail('report_setting_comparison_unavailable','The requested setting has no comparison.')
                    if 'comparison' in e:adv.prepare_comparison(s,e['comparison'],bound=bound)
                    rec['before'].update(comparison=row.values['comparison'] or None,comparison_status='read' if row.values['comparison'] else 'not_applicable')
                    if has_value(e) and not (s['controls'].get('value') or s['controls'].get('period_button')):
                        before=adv.prepare_right(s,e,bound=bound)
                        rec['before'].update(value=row.values['right_value'],value_status='read' if isinstance(row.values['right_value'],str) else 'unavailable')
                        if before is not None:rec['before']['details']['values']=before
                # The frequent comparison-only call has completed its full
                # preflight in this owned editor. Reuse that witness rather
                # than canceling and opening the identical draft a third time.
                if len(entries)==1 and set(entries[0])&set(OPTION_KEYS)=={'comparison'}:
                    started=0;r.stage='apply_settings';effects=r.setting_effects
                    adv.set(s,e['comparison'],bound=bound)
                    preapplied.add(0)
                    if adv.applied:targets[0]=r.by_index(s,rebind=r.setting_effects!=effects)
                    started=None
        for s,e,rec in zip(targets,entries,records):
            check_applicability(rec['before'],e)
        for i,(s,e,rec) in enumerate(zip(targets,entries,records)):
            started=i;r.stage='apply_settings';s=r.by_index(s,rebind=bool(completed) and r.changes_started and 'name' in e);ct=s['controls'];prior=rec['before']
            r.clean()
            wanted_use=e.get('enabled',True if 'use' in ct and any(k in e for k in VALUE_KEYS) else prior['enabled'])
            witness=dict(enabled=wanted_use if 'use' in ct else None,comparison=e.get('comparison'))
            hidden_value=has_value(e) and not (ct.get('value') or ct.get('period_button'))
            if 'comparison' in e and not hidden_value and i not in preapplied:
                effects=r.setting_effects
                if ct.get('comparison'):
                    r.require_writable(ct['comparison'],s)
                    if r.read_item(s)['comparison']!=e['comparison']:
                        scalar_selection(r,ct['comparison'],dict(value=e['comparison']))
                else:
                    with Advanced(r) as adv:adv.set(s,e['comparison'])
                s=r.by_index(s,rebind=r.setting_effects!=effects);ct=s['controls']
            value_requested=has_value(e)
            if 'use' in ct:
                # A value can sometimes be edited while its use checkbox
                # stays false. Do not trigger the use-change handlers just
                # to fill such a field.
                needs_enable=wanted_use is True
                if value_requested and wanted_use is False:
                    obj=ct.get('period_button') or ct.get('value')
                    if obj is not None:
                        visible,writable=r.flags(obj,s,r.observation())
                        needs_enable=visible is True and writable is False
                if needs_enable:
                    changed_use=r.change_use(s,True);s=r.by_index(s,rebind=changed_use);ct=s['controls']
            obj=ct.get('value');selection=e.get('select')
            effects=r.setting_effects
            if hidden_value:
                with Advanced(r) as adv:witness.update(adv.set(s,e.get('comparison'),entry=e))
                witness['comparison']=e.get('comparison',prior['comparison'])
            elif 'period' in e:
                period=periods.get(s['index']) or Period(r,s)
                period.setting=s
                witness['period']=period.set(e['period'])
            elif 'values' in e or selection and 'values' in selection:
                r.require_writable(obj,s);opts=selection or dict(values=e['values'])
                result=r.selection('select_values',obj,with_limits(opts,r))
                if result.get('verified') is not True or not isinstance(result.get('values_after'),list):
                    P.fail('value_not_confirmed','The separate accepted list values are unconfirmed.')
                witness.update(values=result['values_after'],list_changed=result.get('changed'));rec['selection']=result
                if result.get('values_before') is not None:prior['details']['values']=result['values_before']
                r.leave_list_focus(s)
            elif obj and obj.get('type')=='CheckBoxField' and 'value' in e:
                r.require_writable(obj,s)
                with r.mutation():r.call('set_check',obj,checked=boolean(e['value']))
                witness.update(value=e['value'],input=True)
            elif selection or 'value' in e and e['value']:
                r.require_writable(obj,s);result=scalar_selection(r,obj,selection or dict(value=e['value']))
                witness.update(value=result.get('value_after'),presentation=result.get('presentation'),
                               verification=result.get('verification'),selected=True)
                rec['selection']=result
            elif 'text' in e or 'value' in e:
                r.require_writable(obj,s);requested=e.get('text',e.get('value'))
                # A joined list is not a scalar clear. An explicit text
                # input still needs the actual writable scalar/editor.
                if e.get('comparison',prior['comparison']) in LIST_COMPARISONS:
                    P.fail('report_setting_value_unavailable','Use values=[] or select_values for a list-valued setting.')
                before=r.read_item(s)
                if before['value_status']!='read' or before['value']!=requested:
                    with r.mutation():
                        if 'value' in e:r.call('clear',obj)
                        else:
                            accepted=r.call('input_text',obj,text=requested,finish=True)
                            if accepted.get('committed') is not True:
                                P.fail('value_not_confirmed','The input did not confirm a committed value.')
                witness['value']=requested;witness['input']=True
            s=r.by_index(s,rebind=r.setting_effects!=effects)
            effects=r.setting_effects
            if 'use' in s['controls'] and wanted_use is not None:r.change_use(s,wanted_use)
            s=r.by_index(s,rebind=r.setting_effects!=effects)
            completed.append((i,s,e,witness));started=None
    except Exception as exc:
        error=B.error(exc);failure_stage=r.stage
        if started is not None:records[started].update(status='failed',**error)
    # Verify the final visible/accepted state, including earlier items and
    # the implicit use policy. No repeat mutation to make readback succeed.
    r.stage='verify';hidden_after={}
    if completed and safe(r.c) and r.opened is None:
        try:
            checks=[(i,s,e,w) for i,s,e,w in completed if w.get('comparison') is not None and not s['controls'].get('comparison')]
            if checks:
                with Advanced(r) as adv:
                    for i,s,e,w in checks:
                        n,row=adv.match(s)
                        hidden_after[i]=dict(comparison=row.values['comparison'],right=row.values['right_value'])
                        if 'hidden_values' in w:hidden_after[i]['values']=adv.read_right_values(n,row)
        except Exception as exc:error=error or B.error(exc)
        for i,s,e,w in completed:
            rec=records[i]
            try:
                if r.opened is not None or not safe(r.c):raise B.Failure('report_settings_changed','The final report state is unknown.')
                s=r.by_index(s,rebind=bool(r.changes_started));ct=s['controls'];after=r.read_item(s);rec['after']=after
                if i in hidden_after:after.update(comparison=hidden_after[i]['comparison'],comparison_status='read')
                if w['enabled'] is not None and after['enabled'] is not w['enabled']:
                    P.fail('value_not_confirmed','The final use flag differs from the requested state.')
                if w.get('comparison') is not None and after['comparison']!=w['comparison']:
                    P.fail('value_not_confirmed','The final comparison differs from the requested state.')
                verified=True
                if 'hidden_values' in w or 'hidden_value' in w:
                    observed=hidden_after.get(i,{})
                    after.update(value=observed.get('right'),value_status='read' if isinstance(observed.get('right'),str) else 'unavailable')
                    if 'hidden_values' in w:
                        values=observed.get('values')
                        if not isinstance(values,list) or Counter(values)!=Counter(w['hidden_values']):
                            P.fail('value_not_confirmed','The final hidden list differs from the requested values.')
                        after['details']['values']=values
                    elif 'right' not in observed or observed['right']!=w['hidden_value']:
                        P.fail('value_not_confirmed','The final hidden value differs from the requested value.')
                    if w.get('hidden_selected'):rec['verification']='selected_presentation'
                    if w.get('hidden_verification')=='numeric_equivalent':
                        verified=None;rec['verification']='numeric_equivalent'
                elif 'period' in w:
                    p=Period(r,s).read();after['details']['period']=p
                    wanted=e['period'];mode='preset' if 'preset' in wanted else 'absolute'
                    if not p['start'] or not p['end'] or p['mode']!=mode or any(p.get(k)!=v for k,v in wanted.items()):P.fail('value_not_confirmed','The final period changed.')
                elif 'values' in w:
                    actual=current_values(r,ct['value']);after['details']['values']=actual;after['kind']='list'
                    if Counter(actual)!=Counter(w['values']):P.fail('value_not_confirmed','The final separate list values changed.')
                    r.leave_list_focus(s)
                elif 'value' in w:
                    actual=after['value'];expected=w['value']
                    if w.get('selected'):
                        presentation=r.observation().text(ct['value'],'presentation')
                        if presentation!=w['presentation'] or actual!=expected:P.fail('value_not_confirmed','The accepted selection presentation changed.')
                        rec['verification']='selected_presentation'
                        if w['verification']=='numeric_equivalent':verified=None;rec['verification']='numeric_equivalent'
                    elif actual!=expected:
                        if r.S._numeric_equivalent(actual,expected):verified=None;rec['verification']='numeric_equivalent'
                        else:P.fail('value_not_confirmed','The final accepted value differs from the request.')
                different=confirmed_change(rec['before'],after,e,w)
                rec.update(status='unchanged' if different is False else 'applied',verified=verified,changed=different)
            except Exception as exc:
                detail=B.error(exc);rec.update(status='failed',verified=False if detail.get('code')=='value_not_confirmed' else None,**detail)
                rec['changed']=observed_change(rec['before'],rec['after'])
                error=error or detail
    elif completed:
        for i,*_ in completed:records[i].update(status='failed',verified=None,code='report_settings_changed',error='The final report state is unknown.')
        error=error or dict(code='report_settings_changed',error='The final report state is unknown.')
    if started is not None and safe(r.c) and r.opened is None:
        try:
            s=r.by_index(targets[started]);records[started]['after']=r.read_item(s)
            records[started]['changed']=observed_change(records[started]['before'],records[started]['after'])
        except Exception:
            pass
    count=sum(rec['status'] in ('applied','unchanged') for rec in records)
    ok=error is None and count==len(records)
    changed=True if any(rec.get('changed') is True for rec in records) else (None if any(rec.get('changed') is None for rec in records) and r.changes_started else False)
    result=dict(ok=ok,complete=ok,verified=True if ok and all(x['verified'] is True for x in records) else
        None if ok or any(x['verified'] is None for x in records) else False,results=records,completed_count=count,
        changes_started=r.changes_started,changed=changed,ui_changed=r.ui_changed)
    if error:result.update(error,stage=failure_stage or r.stage)
    if error or r.opened is not None:
        result.update(r.restoration())
    # Before/after are observations, not new references to a possibly rebuilt
    # form or to a closed selection editor. Only get_report_settings publishes
    # current control addresses.
    for record in records:
        for side in ('before','after'):
            item=record.get(side)
            if isinstance(item,dict):
                item.pop('key',None);item.pop('handle',None)
                item['details']={k:v for k,v in item.get('details',{}).items() if k in ('period','values')}
        if isinstance(record.get('selection'),dict):
            record['selection']={k:v for k,v in record['selection'].items() if k in ('ok','verified','verification','accepted_value_verified','type_selected','type_verified','presentation','value_after','values_after','values_before','changed','method')}
    return result


def run(S,c,action,key,handle,*,settings=None,include_details=False,max_rows=500,timeout=180):
    args=dict(key=key,handle=handle,max_rows=max_rows,timeout=timeout)
    if action=='set_report_settings':args['settings']=settings
    else:args['include_details']=include_details
    bad=public_error(action,args)
    if bad:return bad
    normalized=entries(settings) if action=='set_report_settings' else None
    def operation(scope):
        r=None
        token=B.STRICT_PENDING.set(True)
        try:
            with P.clean_lists_scope(scope):
                r=Report(S,c,scope,key,handle,max_rows,timeout)
                return recorded(r,normalized,include_details)
        except Exception as exc:
            out=dict(ok=False,complete=False,**B.error(exc))
            if r:
                if action=='get_report_settings':out=r.interrupted_read(exc)
                out.update(stage=r.stage,changes_started=r.changes_started,ui_changed=r.ui_changed)
                if action!='get_report_settings':out.update(r.restoration())
            return out
        finally:B.STRICT_PENDING.reset(token)
    return M.composed(S,c,action,args,operation,seconds=timeout)
